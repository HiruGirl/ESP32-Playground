import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
const WebSocket = require("./backend/node_modules/ws");
const BASE = "http://127.0.0.1:8760";
const arg = process.argv[2] || "oled_hello";

const res = await (await fetch(`${BASE}/api/sessions`, {
  method: "POST", headers: { "content-type": "application/json" },
  body: JSON.stringify({
    chip: "esp32",
    firmware: `/home/user/ESP32-Playground/examples/${arg}/prebuilt/firmware.bin`,
    ...(process.env.NOELF ? {} : { elf: `/home/user/ESP32-Playground/examples/${arg}/prebuilt/firmware.elf` }),
    icount: Number(process.env.IC || 10),
  }),
})).json();
console.log("session", res.id, res.state);
const ws = new WebSocket(`ws://127.0.0.1:8760/ws?session=${res.id}`);
const kinds = {};
let uart = "";
const samples = [];
ws.on("message", (buf) => {
  try {
    const m = JSON.parse(buf.toString());
    kinds[m.kind] = (kinds[m.kind] || 0) + 1;
    if (m.kind === "uart") uart += m.data || "";
    if (m.kind === "console") uart += "\n[CONSOLE] " + (m.data || "");
    if (m.kind === "exit") samples.push("EXITOUT>>" + m.output);
    if (m.kind === "wifi" && samples.length < 12) samples.push("WIFI " + JSON.stringify(m.state || m).slice(0, 120));
    if (m.kind === "log" && samples.length < 40) samples.push("LOG " + JSON.stringify(m).slice(0, 130));
  } catch {}
});
if (process.env.ATTACH === "1") setTimeout(() => { console.log("sending i2cAttach"); ws.send(JSON.stringify({ kind: "i2cAttach", dev: 6, bus: 0, addr: 0x3c })); }, 4000);

setTimeout(async () => {
  console.log("KINDS:", JSON.stringify(kinds));
  console.log("SAMPLES:\n" + samples.join("\n"));
  console.log("UARTTAIL:\n" + uart.replace(/\x1b\[[0-9;]*m/g, "").replace(/[\x00-\x08\x0b-\x1f]/g, "").slice(-600));
  await fetch(`${BASE}/api/sessions/${res.id}`, { method: "DELETE" }).catch(() => {});
  ws.close(); process.exit(0);
}, Number(process.env.SECS || 60000));
