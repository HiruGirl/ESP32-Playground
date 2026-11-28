// SCRATCH probe — Marauder CYD run evidence. Not for commit.
import { writeFileSync } from "node:fs";
import WebSocket from "./backend/node_modules/ws/index.js";

const BASE = "http://127.0.0.1:8760";
const run = process.argv[2] ?? "marauder";
const fw = process.argv[3] ?? "work/firmware/marauder-4mb.bin";
const seconds = Number(process.argv[4] ?? 60);
const cmd = process.argv[5] ?? ""; // optional uart input after 40s

const res = await fetch(`${BASE}/api/sessions`, {
  method: "POST",
  headers: { "content-type": "application/json" },
  body: JSON.stringify({
    chip: "esp32",
    firmware: fw,
    icount: 3,
    tft: { bus: 2, dcPin: 2, w: 240, h: 320 },
  }),
});
const info = await res.json();
if (!info.id) { console.log("create failed:", JSON.stringify(info)); process.exit(1); }
console.log("session", info.id);

const ws = new WebSocket(`ws://127.0.0.1:8760/ws?session=${info.id}`);
const uart = [];
let tftCount = 0, gpioCount = 0;
const canvas = Buffer.alloc(320 * 320 * 3, 0); // raw panel RGB
let madctl = 0, lastRect = null;

ws.on("message", (raw) => {
  const m = JSON.parse(raw.toString());
  if (m.kind === "uart") { uart.push(m.data); process.stdout.write(m.data); }
  else if (m.kind === "tft") {
    tftCount++;
    madctl = m.madctl;
    const px = Buffer.from(m.data, "base64");
    for (let row = 0; row < m.h; row++) {
      for (let col = 0; col < m.w; col++) {
        const i = (row * m.w + col) * 2;
        const v = (px[i] << 8) | px[i + 1];
        const x = m.x + col, y = m.y + row;
        const o = (y * 320 + x) * 3;
        canvas[o] = ((v >> 11) & 31) * 255 / 31;
        canvas[o + 1] = ((v >> 5) & 63) * 255 / 63;
        canvas[o + 2] = (v & 31) * 255 / 31;
      }
    }
    lastRect = { x: m.x, y: m.y, w: m.w, h: m.h };
    if (tftCount <= 3 || tftCount % 50 === 0)
      console.log(`\n[tft #${tftCount}] rect=${m.x},${m.y} ${m.w}x${m.h} madctl=0x${m.madctl.toString(16)}`);
  } else if (m.kind === "gpio") gpioCount++;
  else if (m.kind === "log") console.log("\n[log]", m.text ?? m.data);
});

ws.on("open", () => console.log("ws open"));

setTimeout(() => {
  if (cmd) { ws.send(JSON.stringify({ kind: "uartInput", uart: 0, data: cmd })); console.log("\n>> sent:", JSON.stringify(cmd)); }
}, Math.min(40000, seconds * 700));

setTimeout(() => {
  writeFileSync(`/tmp/${run}-uart.log`, uart.join(""));
  // raw-panel PPM (rotation applied by render script later)
  const ppm = Buffer.alloc(15 + 320 * 320 * 3);
  ppm.write("P6\n320 320\n255\n");
  canvas.copy(ppm, 15);
  writeFileSync(`/tmp/${run}-panel.ppm`, ppm);
  console.log(`\n--- done: uart ${uart.join("").length}B, tft frames ${tftCount}, gpio ${gpioCount}, last rect`, lastRect);
  ws.close();
  process.exit(0);
}, seconds * 1000);
