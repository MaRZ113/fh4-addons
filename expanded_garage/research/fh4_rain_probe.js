// Read-only Frida probe for FH4 rain drops (ForzaHorizon4.exe, sha256 b838a79a...abbe).
//
// .text is encrypted on disk and decrypted at start-up, so every address below comes from plaintext .rdata
// (strings, RTTI, vtables) at the preferred base 0x140000000 and is rebased at runtime.
//
// Stage "scan" (default): only reads memory. Finds the code that references the raindrop/glass strings in
//   the decrypted .text and reports the containing function starts (RVA).
// Stage "hook": also attaches Interceptor to the renderer vtable methods and the functions found by "scan",
//   counts calls per second and dumps the first calls' arguments (with any game:\ paths reachable from them).
//   Interceptor patches code; the protection may checksum it and close the game. That is a crash, not data loss.
//
// Usage: frida -n ForzaHorizon4.exe -l fh4_rain_probe.js  (then in the REPL: stage("hook"), report())

'use strict';

const PREFERRED = ptr('0x140000000');
const exe = Process.getModuleByName('ForzaHorizon4.exe');
const delta = exe.base.sub(PREFERRED);
const R = va => ptr(va).add(delta);
const rva = p => '0x' + p.sub(exe.base).toString(16);

const TEXT = { va: 0x140001000, size: 79393280 };

const STRINGS = {
  'interiorwindows\\glasslfint': 0x145590d08,
  'interiorwindows\\glassrfint': 0x145590d28,
  'IsInteriorWindshield': 0x145590cf0,
  'CarModelInstance::Bind': 0x145590d58,
  'DynamicRainDropRenderer11:TexCoord2': 0x145573008,
  'DynamicRainDropRenderer11:CarPos': 0x145572f90,
  'RainDropTextureRenderer11:Final': 0x1455bab80,
  'WindshieldWiperMaskRenderer11:Final': 0x1455aadf8,
  'CPresentation::LoadResource': 0x145b731e0,
};

// vtables found from RTTI (rtti_vtables.py); slot 0 is the destructor.
const VTABLES = {
  WindshieldDynamicRainDropRenderer11: [0x1434066e0, 0x14342e560, 0x143425da0, 0x1434392b0, 0x143443bf0,
                                        0x143439310, 0x14342a190, 0x14342b190],
  WindshieldWiperMaskRenderer11: [0x14365ff60, 0x1436629a0, 0x143666f60, 0x143660000, 0x143664f20,
                                  0x143664890, 0x143662800],
  RainDropTextureRenderer11: [0x1436e97e0, 0x1436ea260, 0x1436e9b50, 0x1436ebdf0, 0x1436ebd90, 0x1436eaed0,
                              0x1436eafd0, 0x1436ea210, 0x1436ea1f0, 0x1436ea220],
};

function functionStart(site) {
  // MSVC pads functions with int3; walk back to the first byte after a run of >= 2 0xCC.
  for (let back = 0; back < 0x8000; back++) {
    const p = site.sub(back);
    if (p.readU8() === 0xcc && p.sub(1).readU8() === 0xcc) return p.add(1);
  }
  return null;
}

const found = {};
function scan() {
  // Addresses stay below 2^53, so plain Number arithmetic is exact and much faster than NativePointer.
  const targets = new Map(Object.entries(STRINGS).map(([k, v]) => [Number(R(v).toString()), k]));
  const start = R(TEXT.va);
  const CHUNK = 1 << 22;
  for (let off = 0; off < TEXT.size; off += CHUNK) {
    const n = Math.min(CHUNK + 16, TEXT.size - off);
    const base = start.add(off);
    const baseNum = Number(base.toString());
    const view = new DataView(base.readByteArray(n));
    for (let i = 0; i + 4 <= n; i++) {
      const disp = view.getInt32(i, true);
      for (const tail of [4, 5, 8]) {
        const name = targets.get(baseNum + i + tail + disp);
        if (name) {
          const site = base.add(i);
          const fn = functionStart(site);
          (found[name] = found[name] || []).push({ site: rva(site), fn: fn ? rva(fn) : null });
        }
      }
    }
  }
  send({ scan: found });
  return found;
}

function paths(p, depth) {
  // Collect game:\ strings reachable through a few pointer hops (model paths of model instances).
  const out = [];
  const seen = new Set();
  (function walk(q, d) {
    if (d < 0 || q.isNull() || seen.has(q.toString())) return;
    seen.add(q.toString());
    for (let k = 0; k < 24; k++) {
      let v;
      try { v = q.add(8 * k).readPointer(); } catch (e) { return; }
      try {
        const s = v.readCString(96);
        if (s && /^game:\\/i.test(s)) out.push(`+${(8 * k).toString(16)}${d < depth ? '*' : ''} ${s}`);
      } catch (e) { /* not a string */ }
      if (d > 0) walk(v, d - 1);
    }
  })(p, depth);
  return out.slice(0, 12);
}

const counts = {};
const dumps = {};
function attach(name, address) {
  Interceptor.attach(address, {
    onEnter(args) {
      counts[name] = (counts[name] || 0) + 1;
      if ((dumps[name] = dumps[name] || []).length < 6) {
        dumps[name].push({
          caller: rva(this.returnAddress),
          args: [0, 1, 2, 3].map(i => args[i].toString()),
          paths: [0, 1, 2].map(i => paths(args[i], 2)),
        });
      }
    },
  });
}

function stage(kind) {
  if (!Object.keys(found).length) scan();
  if (kind !== 'hook') return;
  for (const [cls, slots] of Object.entries(VTABLES))
    slots.forEach((va, i) => { if (i > 0) attach(`${cls}[${i}]`, R(va)); });
  for (const [name, sites] of Object.entries(found))
    for (const fn of new Set(sites.map(s => s.fn).filter(Boolean)))
      attach(`${name}@${fn}`, exe.base.add(ptr(fn)));
  send({ hooked: Object.keys(counts).length });
}

function report() {
  send({ counts, dumps });
  return { counts, dumps };
}

rpc.exports = { scan, stage, report };
send({ base: exe.base.toString(), delta: delta.toString() });
