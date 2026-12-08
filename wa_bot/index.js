import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";
import dotenv from "dotenv";
import pino from "pino";
import qrcode from "qrcode-terminal";
import makeWASocket, {
  DisconnectReason,
  fetchLatestBaileysVersion,
  useMultiFileAuthState,
} from "@whiskeysockets/baileys";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ROOT_DIR = path.resolve(__dirname, "..");

dotenv.config({ path: path.join(ROOT_DIR, ".env") });

const RAW_HOST = (process.env.HOST || "127.0.0.1").trim();
const API_HOST = RAW_HOST === "0.0.0.0" || RAW_HOST === "::" ? "127.0.0.1" : RAW_HOST;
const API_PORT = process.env.PORT || "8000";
const API_BASE = `http://${API_HOST}:${API_PORT}`;

const ALLOWED_NUMBERS = (process.env.WA_ALLOWED_NUMBERS || "")
  .split(",")
  .map((s) => s.replace(/\D/g, "").trim())
  .filter(Boolean);

// Daftar ID Grup WA yang diizinkan (format: 120363xxxx@g.us, pisahkan koma).
// Ketik !groupid di dalam grup WA untuk melihat ID grupnya.
const ALLOWED_GROUP_IDS = (process.env.WA_ALLOWED_GROUP_IDS || "")
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);

// Jika true, bot HANYA merespons di chat "Message Yourself" (dan grup di WA_ALLOWED_GROUP_IDS jika diisi)
const SELF_ONLY = String(process.env.WA_SELF_ONLY || "false").toLowerCase() === "true";

const AUTH_DIR = path.join(__dirname, "auth_info");
const DEFAULT_TVS = (
  process.env.DEFAULT_TV_CHANNELS ||
  "BANTEN TV,MGS TV,TV MU,CAHAYA TV,JAWAPOS TV"
)
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);

// Per-chat interactive state (TV number selection & sheet selection)
const sessions = new Map();
// Track IDs sent by the bot to prevent self-reply loops
const botSentIds = new Set();

let currentWAState = "connecting";
let currentWANumber = null;

async function reportWAStatus(state, number = null) {
  currentWAState = state;
  currentWANumber = number;
  try {
    await fetch(`${API_BASE}/api/wa/status`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ state, number }),
    });
  } catch {
    // Backend may still be starting; heartbeat will retry automatically
  }
}

setInterval(() => {
  reportWAStatus(currentWAState, currentWANumber);
}, 15000);

function rememberSent(sentMsg) {
  const id = sentMsg?.key?.id;
  if (!id) return;
  botSentIds.add(id);
  if (botSentIds.size > 500) {
    const first = botSentIds.values().next().value;
    botSentIds.delete(first);
  }
}

async function sendText(sock, jid, text, quoted) {
  const res = await sock.sendMessage(jid, { text }, quoted ? { quoted } : {});
  rememberSent(res);
  return res;
}

function unwrapMessage(m) {
  let cur = m;
  for (let i = 0; i < 5 && cur; i++) {
    if (cur.ephemeralMessage?.message) {
      cur = cur.ephemeralMessage.message;
    } else if (cur.viewOnceMessage?.message) {
      cur = cur.viewOnceMessage.message;
    } else if (cur.viewOnceMessageV2?.message) {
      cur = cur.viewOnceMessageV2.message;
    } else if (cur.viewOnceMessageV2Extension?.message) {
      cur = cur.viewOnceMessageV2Extension.message;
    } else if (cur.documentWithCaptionMessage?.message) {
      cur = cur.documentWithCaptionMessage.message;
    } else if (cur.deviceSentMessage?.message) {
      cur = cur.deviceSentMessage.message;
    } else if (cur.editedMessage?.message) {
      cur = cur.editedMessage.message;
    } else {
      break;
    }
  }
  return cur;
}

function extractText(msg) {
  const m = unwrapMessage(msg.message);
  if (!m) return "";
  return (
    m.conversation ||
    m.extendedTextMessage?.text ||
    m.imageMessage?.caption ||
    m.videoMessage?.caption ||
    m.buttonsResponseMessage?.selectedDisplayText ||
    m.listResponseMessage?.title ||
    ""
  ).trim();
}

function isDateLike(str) {
  const s = str.trim();
  return (
    /^\d{1,2}[-/.\s]\d{1,2}[-/.\s]\d{4}$/.test(s) ||
    /^\d{4}[-/.\s]\d{1,2}[-/.\s]\d{1,2}$/.test(s) ||
    /^\d{1,2}[-\s]+[A-Za-z]+[-\s]+\d{4}$/.test(s)
  );
}

function getSenderNumber(msg) {
  const jid = msg.key.participant || msg.key.remoteJid || "";
  return jid.split("@")[0].split(":")[0].replace(/\D/g, "");
}

function getMyIdentifiers(sock) {
  const ids = new Set();
  const candidates = [
    sock.user?.id,
    sock.user?.lid,
    sock.authState?.creds?.me?.id,
    sock.authState?.creds?.me?.lid,
  ];
  for (const raw of candidates) {
    if (!raw) continue;
    const base = String(raw).split("@")[0].split(":")[0].replace(/\D/g, "");
    if (base) ids.add(base);
  }
  return ids;
}

function isSelfChat(jid, myIds) {
  const remoteBase = String(jid || "").split("@")[0].split(":")[0].replace(/\D/g, "");
  return Boolean(remoteBase && myIds.has(remoteBase));
}

function isAllowedGroup(jid) {
  return Boolean(jid && jid.endsWith("@g.us") && ALLOWED_GROUP_IDS.includes(jid));
}

function isAllowed(msg, myIds) {
  const jid = msg.key.remoteJid || "";
  if (jid.endsWith("@g.us")) {
    // Di grup: hanya balas jika grup masuk WA_ALLOWED_GROUP_IDS
    if (!isAllowedGroup(jid)) return false;
    if (ALLOWED_NUMBERS.length === 0 || msg.key.fromMe) return true;
    const sender = getSenderNumber(msg);
    return ALLOWED_NUMBERS.includes(sender) || myIds.has(sender);
  }
  // Di chat pribadi:
  if (SELF_ONLY) {
    return isSelfChat(jid, myIds);
  }
  if (ALLOWED_GROUP_IDS.length > 0 && ALLOWED_NUMBERS.length === 0) {
    // Jika fokus ke grup khusus, chat pribadi tetap izinkan self-chat saja agar aman
    return isSelfChat(jid, myIds);
  }
  if (ALLOWED_NUMBERS.length === 0) return true;
  if (msg.key.fromMe) return true;
  const sender = getSenderNumber(msg);
  return ALLOWED_NUMBERS.includes(sender) || myIds.has(sender);
}

async function apiFetch(endpoint, options = {}) {
  const res = await fetch(`${API_BASE}${endpoint}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
  });
  const text = await res.text();
  let data = null;
  try {
    data = JSON.parse(text);
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    throw new Error(data?.detail || `HTTP ${res.status}`);
  }
  return data;
}

async function getTVList() {
  try {
    const st = await apiFetch("/api/status");
    if (st?.config?.default_tv_channels?.length) {
      return st.config.default_tv_channels;
    }
  } catch {
    // fallback to env default
  }
  return DEFAULT_TVS;
}

function formatTVMenu(dateRaw, tvList, sheetName = "AUTO") {
  const lines = [
    `📅 *Konfirmasi Proses Rekap*`,
    `• Tanggal: *${dateRaw}*`,
    `• Sheet Excel: *${sheetName === "AUTO" ? "Auto-detect" : sheetName}*`,
    ``,
    `Pilih stasiun TV dengan *balas angka*:`,
    `0. *SEMUA TV* (${tvList.length} TV)`,
  ];
  tvList.forEach((tv, i) => {
    lines.push(`${i + 1}. ${tv}`);
  });
  lines.push(``);
  lines.push(`*Contoh balasan:*`);
  lines.push(`• \`0\` → proses semua TV`);
  lines.push(`• \`1\` → hanya ${tvList[0]}`);
  lines.push(`• \`1,2,4\` → pilih beberapa TV`);
  lines.push(`• \`sheet\` → ganti pilihan sheet bulan Excel`);
  lines.push(`• \`batal\` → batalkan`);
  return lines.join("\n");
}

function parseTVSelection(input, tvList) {
  const cleaned = input.trim().toLowerCase();
  if (cleaned === "0" || cleaned === "semua" || cleaned === "all") {
    return [...tvList];
  }
  const tokens = cleaned.split(/[,\s+]+/).filter(Boolean);
  if (tokens.length === 0) return null;

  const picked = new Set();
  for (const tok of tokens) {
    if (!/^\d+$/.test(tok)) return null;
    const num = parseInt(tok, 10);
    if (num === 0) return [...tvList];
    if (num < 1 || num > tvList.length) return null;
    picked.add(tvList[num - 1]);
  }
  // Keep canonical TV ordering
  return tvList.filter((tv) => picked.has(tv));
}

async function enqueueAndTrackJob(sock, jid, { dateRaw, selectedTVs, sheetName }) {
  await sendText(
    sock,
    jid,
    `🚀 *Memasukkan antrean background...*\n` +
      `• Tanggal: *${dateRaw}*\n` +
      `• Sheet: *${sheetName === "AUTO" ? "Auto-detect" : sheetName}*\n` +
      `• TV (${selectedTVs.length}): ${selectedTVs.join(", ")}\n\n` +
      `⏳ Mohon tunggu, hasil & file Excel akan otomatis dikirim begitu selesai.`
  );

  let createdJob;
  try {
    const resp = await apiFetch("/api/jobs", {
      method: "POST",
      body: JSON.stringify({
        dates: [dateRaw],
        sheet_name: sheetName,
        tv_channels: selectedTVs,
        upload_to_drive: true,
        source: "whatsapp",
      }),
    });
    createdJob = resp.created?.[0];
    if (!createdJob) {
      throw new Error(resp.errors?.[0]?.error || "Gagal membuat job.");
    }
  } catch (err) {
    await sendText(
      sock,
      jid,
      `❌ *Gagal memulai proses:*\n${err.message}\n\nPastikan server Python (start.bat) sedang berjalan dan Google OAuth sudah login.`
    );
    return;
  }

  // Poll in background until completed or failed
  const jobId = createdJob.id;
  const poll = async () => {
    const maxAttempts = 300; // up to ~12.5 minutes
    for (let i = 0; i < maxAttempts; i++) {
      await new Promise((r) => setTimeout(r, 2500));
      let job;
      try {
        job = await apiFetch(`/api/jobs/${jobId}`);
      } catch {
        continue;
      }

      if (job.status === "failed") {
        await sendText(
          sock,
          jid,
          `❌ *Proses ${job.report_name} Gagal*\nAlasan: ${job.error || job.message}`
        );
        return;
      }

      if (job.status === "completed") {
        const lines = [
          `✅ *Rekap ${job.report_name} Selesai!*`,
          `📑 Sheet sumber: *${job.matched_sheet || job.sheet_name}*`,
          `📊 Total baris: *${(job.total_rows || 0).toLocaleString("id-ID")}*`,
          ``,
        ];
        for (const [tv, cnt] of Object.entries(job.tv_counts || {})) {
          lines.push(`• ${tv}: *${cnt.toLocaleString("id-ID")}* baris`);
        }
        if (job.warnings?.length) {
          lines.push(``);
          lines.push(`⚠️ *Catatan:*`);
          for (const w of job.warnings) lines.push(`• ${w}`);
        }
        if (job.google_sheet_url) {
          lines.push(``);
          lines.push(`🔗 *Google Sheets (Folder Zuki):*`);
          lines.push(job.google_sheet_url);
        }

        await sendText(sock, jid, lines.join("\n"));

        // Send .xlsx document directly to WhatsApp
        if (job.local_xlsx_path && fs.existsSync(job.local_xlsx_path)) {
          try {
            const fileBuffer = fs.readFileSync(job.local_xlsx_path);
            const fileName = path.basename(job.local_xlsx_path);
            const sentDoc = await sock.sendMessage(jid, {
              document: fileBuffer,
              mimetype:
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
              fileName,
              caption: `📎 File Excel rekap ${job.report_name}`,
            });
            rememberSent(sentDoc);
          } catch (docErr) {
            await sendText(
              sock,
              jid,
              `⚠️ Link Google Sheets sudah siap di atas, namun gagal mengirim lampiran .xlsx: ${docErr.message}`
            );
          }
        }
        return;
      }
    }

    await sendText(
      sock,
      jid,
      `⚠️ Pemantauan timeout, silakan cek status terbaru dengan perintah \`!status\` atau buka Web Dashboard.`
    );
  };

  poll().catch((err) => console.error("Poll error:", err));
}

async function handleMessage(sock, msg, myIds) {
  const jid = msg.key.remoteJid;
  if (!jid || jid === "status@broadcast") return;
  if (botSentIds.has(msg.key.id)) return;

  const text = extractText(msg);
  if (!text) return;
  const lower = text.toLowerCase();

  // Utility command: ketik !groupid di dalam grup WA untuk mendapatkan Group ID
  if (lower === "!groupid" && jid.endsWith("@g.us") && msg.key.fromMe) {
    await sendText(
      sock,
      jid,
      `🆔 *ID Grup WhatsApp ini:*\n\`${jid}\`\n\nTambahkan ke file \`.env\`:\n\`WA_ALLOWED_GROUP_IDS=${jid}\`\nlalu restart \`start_wa.bat\`.`,
      msg
    );
    return;
  }

  // Untuk pesan dari akun sendiri (fromMe):
  // hanya izinkan di self-chat ("Message Yourself") atau di grup khusus WA_ALLOWED_GROUP_IDS!
  if (msg.key.fromMe && !isSelfChat(jid, myIds) && !isAllowedGroup(jid)) {
    if (lower.startsWith("!") || lower.startsWith("/")) {
      console.log(`[WA SKIP] Pesan '${text}' diabaikan (bukan self-chat/grup izin). jid=${jid}`);
    }
    return;
  }

  if (!isAllowed(msg, myIds)) {
    if (lower.startsWith("!") || lower.startsWith("/")) {
      console.log(`[WA SKIP] Pesan '${text}' ditolak filter izin. jid=${jid} fromMe=${msg.key.fromMe}`);
    }
    return;
  }

  console.log(`[WA IN] jid=${jid} fromMe=${msg.key.fromMe} text=${JSON.stringify(text)}`);

  // 1. Help / Menu command
  if (lower === "!help" || lower === "!menu" || lower === "/start") {
    const tvList = await getTVList();
    const tvLines = [`0. SEMUA TV (${tvList.length} TV)`];
    tvList.forEach((tv, i) => tvLines.push(`${i + 1}. ${tv}`));
    await sendText(
      sock,
      jid,
      `👋 *Auto Rekap Scoring TV (WhatsApp Bot)*\n\n` +
        `📋 *Pilihan Perintah:*\n` +
        `1️⃣ Kirim tanggal langsung: \`03-11-2026\`\n` +
        `   → Muncul menu pilih TV pakai angka & pilih sheet\n` +
        `2️⃣ Mode cepat 1 baris:\n` +
        `   • \`!rekap 03-11-2026 0\` (semua TV)\n` +
        `   • \`!rekap 03-11-2026 1\` (hanya TV no. 1)\n` +
        `   • \`!rekap 03-11-2026 1,3,5\` (beberapa TV)\n` +
        `3️⃣ Cek status & riwayat: \`!status\`\n` +
        `4️⃣ Cek daftar sheet Excel: \`!sheet\`\n` +
        `5️⃣ Cek ID Grup: \`!groupid\`\n\n` +
        `📺 *Daftar Nomor TV:*\n${tvLines.join("\n")}`,
      msg
    );
    return;
  }

  // 2. Status command
  if (lower === "!status") {
    try {
      const data = await apiFetch("/api/jobs?limit=5");
      const s = data.stats;
      const lines = [
        `📊 *Status Antrean Background*`,
        `Berjalan: ${s.running} | Antre: ${s.queued} | Selesai: ${s.completed} | Gagal: ${s.failed}`,
        ``,
      ];
      if (!data.jobs?.length) {
        lines.push(`Belum ada riwayat proses.`);
      } else {
        const icons = { queued: "🕒", running: "⏳", completed: "✅", failed: "❌" };
        for (const j of data.jobs) {
          const ic = icons[j.status] || "•";
          const info = j.total_rows
            ? `(${j.total_rows.toLocaleString("id-ID")} baris)`
            : `(${j.progress}%)`;
          lines.push(`${ic} *${j.report_name}* ${info}`);
          if (j.google_sheet_url) lines.push(`   ${j.google_sheet_url}`);
        }
      }
      await sendText(sock, jid, lines.join("\n"), msg);
    } catch (err) {
      await sendText(
        sock,
        jid,
        `❌ Tidak dapat terhubung ke server Python (${API_BASE}): ${err.message}`,
        msg
      );
    }
    return;
  }

  // 3. List Excel sheets
  if (lower === "!sheet" || lower === "!sheets") {
    try {
      await sendText(sock, jid, `⏳ Memuat daftar sheet dari Excel sumber...`);
      const data = await apiFetch("/api/sheets?refresh=true");
      const sheets = (data.sheets || []).filter((s) => !s.is_keyword_sheet);
      const lines = [`📑 *Daftar Sheet Aktif di Excel Sumber:*`];
      sheets.forEach((s, i) => lines.push(`${i + 1}. ${s.name}`));
      await sendText(sock, jid, lines.join("\n"));
    } catch (err) {
      await sendText(sock, jid, `❌ Gagal memuat sheet: ${err.message}`);
    }
    return;
  }

  // 4. Active interactive session handling
  const active = sessions.get(jid);
  if (active) {
    if (lower === "batal" || lower === "cancel") {
      sessions.delete(jid);
      await sendText(sock, jid, `❌ Proses dibatalkan.`);
      return;
    }

    if (active.step === "choose_sheet") {
      if (lower === "0" || lower === "auto") {
        active.sheetName = "AUTO";
        active.step = "choose_tv";
        await sendText(
          sock,
          jid,
          formatTVMenu(active.dateRaw, active.tvList, active.sheetName)
        );
        return;
      }
      if (/^\d+$/.test(lower)) {
        const idx = parseInt(lower, 10) - 1;
        if (idx >= 0 && idx < active.availableSheets.length) {
          active.sheetName = active.availableSheets[idx];
          active.step = "choose_tv";
          await sendText(
            sock,
            jid,
            formatTVMenu(active.dateRaw, active.tvList, active.sheetName)
          );
          return;
        }
      }
      await sendText(
        sock,
        jid,
        `⚠️ Balas angka *0* (Auto-detect) atau *1–${active.availableSheets.length}*, atau ketik \`batal\`.`
      );
      return;
    }

    if (active.step === "choose_tv") {
      if (lower === "sheet") {
        try {
          await sendText(sock, jid, `⏳ Mengambil daftar sheet dari Excel sumber...`);
          const data = await apiFetch("/api/sheets?refresh=true");
          const sheets = (data.sheets || [])
            .filter((s) => !s.is_keyword_sheet)
            .map((s) => s.name);
          active.availableSheets = sheets;
          active.step = "choose_sheet";
          const lines = [
            `📑 *Pilih Sheet Bulan Excel* untuk *${active.dateRaw}*:`,
            `0. *Auto-detect* (Rekomendasi)`,
          ];
          sheets.forEach((s, i) => lines.push(`${i + 1}. ${s}`));
          lines.push(``);
          lines.push(`Balas angka sheet yang dipilih (atau \`batal\`).`);
          await sendText(sock, jid, lines.join("\n"));
        } catch (err) {
          await sendText(sock, jid, `❌ Gagal mengambil daftar sheet: ${err.message}`);
        }
        return;
      }

      const selectedTVs = parseTVSelection(text, active.tvList);
      if (selectedTVs && selectedTVs.length > 0) {
        sessions.delete(jid);
        await enqueueAndTrackJob(sock, jid, {
          dateRaw: active.dateRaw,
          selectedTVs,
          sheetName: active.sheetName,
        });
        return;
      }
    }
  }

  // 5. Explicit !rekap command (supports 1-line shortcut: !rekap 03-11-2026 1,2)
  if (lower.startsWith("!rekap") || lower.startsWith("/proses")) {
    const rest = text.replace(/^(!rekap|\/proses)\s*/i, "").trim();
    if (!rest) {
      await sendText(
        sock,
        jid,
        `Gunakan format:\n• \`!rekap 03-11-2026\` (pilih TV lewat angka)\n• \`!rekap 03-11-2026 1,2\` (langsung proses TV 1 & 2)\n• \`!rekap 03-11-2026 0\` (langsung semua TV)`,
        msg
      );
      return;
    }

    const tvList = await getTVList();
    // Check if user passed: "<date> <numbers>"
    const parts = rest.split(/\s+/);
    const maybeDate = parts[0];
    const maybeNums = parts.slice(1).join(" ").trim();

    if (isDateLike(maybeDate) && maybeNums) {
      const selectedTVs = parseTVSelection(maybeNums, tvList);
      if (selectedTVs && selectedTVs.length > 0) {
        sessions.delete(jid);
        await enqueueAndTrackJob(sock, jid, {
          dateRaw: maybeDate,
          selectedTVs,
          sheetName: "AUTO",
        });
        return;
      }
    }

    if (!isDateLike(rest)) {
      await sendText(
        sock,
        jid,
        `❌ Format tanggal tidak dikenali. Contoh: \`!rekap 03-11-2026\``,
        msg
      );
      return;
    }

    sessions.set(jid, {
      step: "choose_tv",
      dateRaw: rest,
      tvList,
      sheetName: "AUTO",
      availableSheets: [],
    });
    await sendText(sock, jid, formatTVMenu(rest, tvList, "AUTO"), msg);
    return;
  }

  // 6. Direct date message (e.g. "03-11-2026")
  if (isDateLike(text)) {
    const tvList = await getTVList();
    sessions.set(jid, {
      step: "choose_tv",
      dateRaw: text,
      tvList,
      sheetName: "AUTO",
      availableSheets: [],
    });
    await sendText(sock, jid, formatTVMenu(text, tvList, "AUTO"), msg);
  }
}

async function startBot() {
  fs.mkdirSync(AUTH_DIR, { recursive: true });
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const { version } = await fetchLatestBaileysVersion();

  const sock = makeWASocket({
    version,
    auth: state,
    logger: pino({ level: "silent" }),
    printQRInTerminal: false,
    browser: ["Auto Rekap Scoring", "Chrome", "1.0.0"],
  });

  sock.ev.on("creds.update", saveCreds);

  sock.ev.on("connection.update", (update) => {
    const { connection, lastDisconnect, qr } = update;
    if (qr) {
      reportWAStatus("qr", null);
      console.log("\n====================================================");
      console.log("Scan QR Code di bawah ini dari WhatsApp (Linked Devices):");
      console.log("====================================================\n");
      qrcode.generate(qr, { small: true });
    }
    if (connection === "open") {
      const me = sock.user?.id?.split(":")[0] || "unknown";
      reportWAStatus("connected", me);
      console.log(`\n✅ WhatsApp Bot TERHUBUNG! Nomor: ${me}`);
      console.log(`🔗 Terhubung ke Backend API: ${API_BASE}`);
      console.log(`Ketik '!menu' atau kirim tanggal '03-11-2026' di WhatsApp.\n`);
    }
    if (connection === "close") {
      const code = lastDisconnect?.error?.output?.statusCode;
      const shouldReconnect = code !== DisconnectReason.loggedOut;
      reportWAStatus(shouldReconnect ? "connecting" : "disconnected", null);
      console.log(
        `⚠️ Koneksi WhatsApp terputus (kode: ${code}). ${
          shouldReconnect ? "Menyambung ulang dalam 3 detik..." : "Session logout. Hapus folder wa_bot/auth_info untuk scan QR ulang."
        }`
      );
      if (shouldReconnect) {
        setTimeout(startBot, 3000);
      }
    }
  });

  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    if (type !== "notify" && type !== "append") return;
    const myIds = getMyIdentifiers(sock);
    const nowSec = Math.floor(Date.now() / 1000);
    for (const msg of messages) {
      try {
        // Untuk type "append" (sering dipakai WA saat pesan dikirim dari HP sendiri),
        // abaikan pesan riwayat lama (> 90 detik yang lalu) agar tidak memproses chat lama.
        if (type === "append") {
          const ts = Number(msg.messageTimestamp || 0);
          if (ts > 0 && nowSec - ts > 90) continue;
        }
        const previewText = extractText(msg);
        if (previewText && (previewText.startsWith("!") || previewText.startsWith("/"))) {
          console.log(
            `[WA EVT] type=${type} jid=${msg.key.remoteJid} fromMe=${msg.key.fromMe} myIds=[${[...myIds].join(",")}] text=${JSON.stringify(previewText)}`
          );
        }
        await handleMessage(sock, msg, myIds);
      } catch (err) {
        console.error("Message handler error:", err);
      }
    }
  });
}

process.on("SIGINT", async () => {
  await reportWAStatus("disconnected", null);
  process.exit(0);
});

console.log("Menyalakan WhatsApp Baileys Bot...");
reportWAStatus("connecting", null);
startBot().catch((err) => {
  reportWAStatus("disconnected", null);
  console.error("Fatal error starting WA Bot:", err);
  process.exit(1);
});
