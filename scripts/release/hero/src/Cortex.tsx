/**
 * v2.8.0 "Cortex" motif: a layered neural constellation and synaptic cascade.
 *
 * The codename is the brief. v2.8.0 moves AI translation in-process, adds the
 * Plugin Hub, embeds OCR, and unifies media sources. Cortex is the nervous
 * system wiring those parts together: a central soma surrounded by three
 * cortical rings of 25 nodes (5 inner hubs, 10 association nodes, 10 outer
 * integration nodes), linked by curved axonal pathways.
 *
 * COLOUR & MARK VOCABULARY
 * Uses the shared brand ramp radially from the soma outward: warm amber at
 * the core, cream through the association layer, and cool cyan at the outer
 * cortical perimeter.
 *
 * THE BEAT
 * Twenty-five beats per loop, one every six frames (divisible by both 10 fps
 * GIF and 15 fps WebP decimation). On each beat, a synaptic pulse travels
 * along an axonal curve into the next cortical node, blooming it with an
 * expanding ripple ring.
 *
 * LOOP CONTRACT
 * Motion is driven directly from raw `frame`:
 * - The outer graduated cortical ring (75 ticks, 25 major) rotates by
 *   2 / 25 of a turn per loop, advancing 2 / 625 of a turn per beat (no
 *   wagon-wheel aliasing) and landing on an exact symmetry multiple at `dur`.
 * - The light sweep (1 rev/loop) and breath (2 cycles/loop) complete integer
 *   cycles at `dur`.
 * - The 25-beat synaptic cascade is periodic over `dur` by construction.
 */

import { AMBER, AMBER_BRIGHT, BEATS_PER_LOOP, BRAND_RAMP, CREAM, CYAN_PULSE, EASE } from "./theme";
import { clamp01, Ctx, gGlow, Geometry, mulberry32, smooth, withAlpha } from "./brand";

const TAU = Math.PI * 2;

export interface CortexFrame {
  frame: number;
  dur: number;
  seed?: number;
}

interface Node {
  id: number;
  layer: 0 | 1 | 2;
  /** normalised coordinates relative to (cx, cy) in units of S */
  dx: number;
  dy: number;
  /** normalised radius from centre in units of S */
  rNorm: number;
  size: number;
  parent: number | null;
  ctrlDx: number;
  ctrlDy: number;
}

interface Bridge {
  a: number;
  b: number;
  ctrlDx: number;
  ctrlDy: number;
}

interface Dendrite {
  nodeIdx: number;
  ex: number;
  ey: number;
}

interface CortexGraph {
  nodes: Node[];
  bridges: Bridge[];
  dendrites: Dendrite[];
  microDots: { dx: number; dy: number; r: number; a: number }[];
  /** Firing sequence of length BEATS_PER_LOOP (25). */
  cascade: { from: number | null; to: number; ctrlDx: number; ctrlDy: number }[];
}

const CENTRE_X = 0.655;
const CENTRE_Y = 0.52;
const RING_R = 0.435;
const RING_TICKS = 75; // 25 major marks, 3 ticks per beat

const SIGNAL_TRAVEL = 5;
const SIGNAL_DECAY = 14;
const BLOOM_ATTACK = 2;
const BLOOM_DECAY = 9;

function rampAt(t: number): [number, number, number] {
  const n = BRAND_RAMP.length - 1;
  const x = clamp01(t) * n;
  const i = Math.min(n - 1, Math.floor(x));
  const f = x - i;
  const a = BRAND_RAMP[i];
  const b = BRAND_RAMP[i + 1];
  return [
    Math.round(a[0] + (b[0] - a[0]) * f),
    Math.round(a[1] + (b[1] - a[1]) * f),
    Math.round(a[2] + (b[2] - a[2]) * f),
  ];
}

/** Radial colour depth: 0 at outer rim (cyan), 1 at soma core (amber). */
function depthAt(distNorm: number): number {
  return Math.pow(clamp01(1 - distNorm / 0.44), 0.85);
}

/** Fade marks smoothly around the top-left title block. */
function textFade(x: number, y: number, geo: Geometry): number {
  const ax = geo.W * 0.17;
  const ay = geo.H * 0.225;
  const R = geo.S * 0.29;
  const dx = (x - ax) / 1.3;
  const dy = y - ay;
  return smooth(clamp01(Math.hypot(dx, dy) / R));
}

function angDist(a: number, b: number): number {
  let d = Math.abs((((a - b) % TAU) + TAU) % TAU);
  if (d > Math.PI) d = TAU - d;
  return d;
}

const gleamAt = (a: number, sweep: number) => Math.exp(-((angDist(a, sweep) / 0.5) ** 2));

function ageOf(frame: number, at: number, dur: number): number {
  return (((frame - at) % dur) + dur) % dur;
}

const graphCache = new Map<number, CortexGraph>();

function buildGraph(seed: number): CortexGraph {
  const cached = graphCache.get(seed);
  if (cached) return cached;

  const rng = mulberry32(seed ^ 0x51a7b3);
  const rand = (min: number, max: number) => min + rng() * (max - min);

  const nodes: Node[] = [];

  // Layer 0: 5 inner hub nodes (id 0..4)
  for (let i = 0; i < 5; i++) {
    const baseAng = -Math.PI / 2 + (i / 5) * TAU;
    const ang = baseAng + rand(-0.14, 0.14);
    const rad = rand(0.14, 0.175);
    const dx = Math.cos(ang) * rad;
    const dy = Math.sin(ang) * rad;
    const sag = rand(-0.22, 0.22);
    nodes.push({
      id: i,
      layer: 0,
      dx,
      dy,
      rNorm: rad,
      size: rand(0.0095, 0.0125),
      parent: null,
      ctrlDx: dx * 0.5 - dy * sag,
      ctrlDy: dy * 0.5 + dx * sag,
    });
  }

  // Layer 1: 10 mid association nodes (id 5..14), 2 per inner hub
  for (let i = 0; i < 10; i++) {
    const parent = Math.floor(i / 2);
    const baseAng = -Math.PI / 2 + (i / 10) * TAU + 0.16;
    const ang = baseAng + rand(-0.12, 0.12);
    const rad = rand(0.245, 0.295);
    const dx = Math.cos(ang) * rad;
    const dy = Math.sin(ang) * rad;
    const p = nodes[parent];
    const vx = dx - p.dx;
    const vy = dy - p.dy;
    const sag = rand(-0.22, 0.22);
    nodes.push({
      id: 5 + i,
      layer: 1,
      dx,
      dy,
      rNorm: rad,
      size: rand(0.0072, 0.01),
      parent,
      ctrlDx: p.dx + vx * 0.5 - vy * sag,
      ctrlDy: p.dy + vy * 0.5 + vx * sag,
    });
  }

  // Layer 2: 10 outer integration nodes (id 15..24), 1 per association node
  for (let i = 0; i < 10; i++) {
    const parent = 5 + i;
    const p = nodes[parent];
    const parentAng = Math.atan2(p.dy, p.dx);
    const ang = parentAng + rand(-0.2, 0.2);
    const rad = rand(0.345, 0.395);
    const dx = Math.cos(ang) * rad;
    const dy = Math.sin(ang) * rad;
    const vx = dx - p.dx;
    const vy = dy - p.dy;
    const sag = rand(-0.24, 0.24);
    nodes.push({
      id: 15 + i,
      layer: 2,
      dx,
      dy,
      rNorm: rad,
      size: rand(0.0055, 0.008),
      parent,
      ctrlDx: p.dx + vx * 0.5 - vy * sag,
      ctrlDy: p.dy + vy * 0.5 + vx * sag,
    });
  }

  // Lateral association bridges around the inner and mid rings
  const bridges: Bridge[] = [];
  for (let i = 0; i < 5; i++) {
    const a = i;
    const b = (i + 1) % 5;
    const na = nodes[a];
    const nb = nodes[b];
    bridges.push({
      a,
      b,
      ctrlDx: (na.dx + nb.dx) * 0.44,
      ctrlDy: (na.dy + nb.dy) * 0.44,
    });
  }
  for (let i = 0; i < 10; i++) {
    const a = 5 + i;
    const b = 5 + ((i + 1) % 10);
    const na = nodes[a];
    const nb = nodes[b];
    bridges.push({
      a,
      b,
      ctrlDx: (na.dx + nb.dx) * 0.48,
      ctrlDy: (na.dy + nb.dy) * 0.48,
    });
    if (i % 2 === 0) {
      const c = 15 + ((i + 1) % 10);
      const nc = nodes[c];
      bridges.push({
        a,
        b: c,
        ctrlDx: (na.dx + nc.dx) * 0.52,
        ctrlDy: (na.dy + nc.dy) * 0.52,
      });
    }
  }

  // Short peripheral dendrites off outer nodes
  const dendrites: Dendrite[] = [];
  for (let idx = 15; idx < 25; idx++) {
    const n = nodes[idx];
    const baseAng = Math.atan2(n.dy, n.dx);
    const count = rng() < 0.5 ? 2 : 1;
    for (let k = 0; k < count; k++) {
      const a = baseAng + rand(-0.75, 0.75);
      const len = rand(0.025, 0.055);
      dendrites.push({
        nodeIdx: idx,
        ex: n.dx + Math.cos(a) * len,
        ey: n.dy + Math.sin(a) * len,
      });
    }
  }

  // Background micro-nodes for cortical texture
  const microDots: { dx: number; dy: number; r: number; a: number }[] = [];
  for (let i = 0; i < 48; i++) {
    const a = rand(0, TAU);
    const rad = rand(0.11, 0.43);
    microDots.push({
      dx: Math.cos(a) * rad,
      dy: Math.sin(a) * rad,
      r: rand(0.0014, 0.0028),
      a: rand(0.2, 0.48),
    });
  }

  // Build 25-beat firing cascade interleaved across the 5 sectors so light
  // dances smoothly around the cortex rather than jumping randomly.
  const cascade: { from: number | null; to: number; ctrlDx: number; ctrlDy: number }[] = [];
  for (let sector = 0; sector < 5; sector++) {
    const hub = sector;
    const midA = 5 + sector * 2;
    const outA = 15 + sector * 2;
    const midB = 5 + sector * 2 + 1;
    const outB = 15 + sector * 2 + 1;

    const pushHop = (toIdx: number) => {
      const n = nodes[toIdx];
      cascade.push({
        from: n.parent,
        to: toIdx,
        ctrlDx: n.ctrlDx,
        ctrlDy: n.ctrlDy,
      });
    };

    pushHop(hub);
    pushHop(midA);
    pushHop(outA);
    pushHop(midB);
    pushHop(outB);
  }

  const graph = { nodes, bridges, dendrites, microDots, cascade };
  graphCache.set(seed, graph);
  return graph;
}

function drawBodyGlow(c: Ctx, geo: Geometry, cx: number, cy: number, pulse: number) {
  const { S } = geo;
  c.save();
  c.globalCompositeOperation = "screen";
  gGlow(c, cx, cy, S * 0.45, "#8a6bff", 0.055);
  gGlow(c, cx + S * 0.22, cy + S * 0.16, S * 0.34, CYAN_PULSE, 0.042);
  gGlow(c, cx - S * 0.14, cy - S * 0.12, S * 0.28, AMBER_BRIGHT, 0.045);
  gGlow(c, cx, cy, S * 0.16, "#ffce92", 0.06 + 0.055 * pulse);
  c.restore();
}

function drawCorticalRing(c: Ctx, geo: Geometry, cx: number, cy: number, rot: number, sweep: number) {
  const { S } = geo;
  const r = S * RING_R;

  c.save();
  c.globalCompositeOperation = "screen";

  // Delicate outer orbital boundary arcs
  const ringArcs = [
    { rad: S * 0.295, a: 0.11, w: S * 0.0011, col: CREAM },
    { rad: S * 0.405, a: 0.14, w: S * 0.0012, col: CYAN_PULSE },
    { rad: r, a: 0.16, w: S * 0.0013, col: CYAN_PULSE },
  ];
  for (const arc of ringArcs) {
    const segs = 96;
    const step = TAU / segs;
    c.lineWidth = arc.w;
    for (let i = 0; i < segs; i++) {
      const a0 = i * step;
      const mx = cx + Math.cos(a0 + step * 0.5) * arc.rad;
      const my = cy + Math.sin(a0 + step * 0.5) * arc.rad;
      const fade = textFade(mx, my, geo);
      if (fade < 0.02) continue;
      const gl = gleamAt(a0, sweep);
      c.strokeStyle = withAlpha(arc.col, arc.a * fade * (0.65 + 0.65 * gl));
      c.beginPath();
      c.arc(cx, cy, arc.rad, a0, a0 + step * 1.03);
      c.stroke();
    }
  }

  // Rotating 75-tick cortical meridian ring (25 major ticks, 3 ticks per beat)
  c.lineCap = "butt";
  for (let i = 0; i < RING_TICKS; i++) {
    const a = rot + (i / RING_TICKS) * TAU;
    const major = i % 3 === 0;
    const ux = Math.cos(a);
    const uy = Math.sin(a);
    const x = cx + ux * r;
    const y = cy + uy * r;
    const fade = textFade(x, y, geo);
    if (fade < 0.02) continue;
    const len = S * (major ? 0.015 : 0.007);
    const gl = gleamAt(a, sweep);
    const [rr, gg, bb] = rampAt(0.06 + 0.14 * gl);
    const alpha = clamp01((major ? 0.42 : 0.2) * fade * (0.65 + 0.8 * gl));
    c.strokeStyle = `rgba(${rr}, ${gg}, ${bb}, ${alpha})`;
    c.lineWidth = S * (major ? 0.002 : 0.0011);
    c.beginPath();
    c.moveTo(cx + ux * (r - len), cy + uy * (r - len));
    c.lineTo(cx + ux * (r + len), cy + uy * (r + len));
    c.stroke();
  }

  c.restore();
}

function drawStaticNetwork(
  c: Ctx,
  geo: Geometry,
  cx: number,
  cy: number,
  graph: CortexGraph,
  sweep: number,
) {
  const { S } = geo;
  const { nodes, bridges, dendrites, microDots } = graph;

  c.save();
  c.globalCompositeOperation = "screen";

  // Micro-nodes
  for (const m of microDots) {
    const x = cx + m.dx * S;
    const y = cy + m.dy * S;
    const fade = textFade(x, y, geo);
    if (fade < 0.02) continue;
    const [rr, gg, bb] = rampAt(depthAt(Math.hypot(m.dx, m.dy)));
    c.fillStyle = `rgba(${rr}, ${gg}, ${bb}, ${m.a * fade})`;
    c.beginPath();
    c.arc(x, y, Math.max(1, m.r * S), 0, TAU);
    c.fill();
  }

  // Lateral bridges
  c.lineCap = "round";
  for (const br of bridges) {
    const na = nodes[br.a];
    const nb = nodes[br.b];
    const ax = cx + na.dx * S;
    const ay = cy + na.dy * S;
    const bx = cx + nb.dx * S;
    const by = cy + nb.dy * S;
    const mx = cx + br.ctrlDx * S;
    const my = cy + br.ctrlDy * S;
    const fade = textFade((ax + bx) * 0.5, (ay + by) * 0.5, geo);
    if (fade < 0.02) continue;
    const midDist = Math.hypot((na.dx + nb.dx) * 0.5, (na.dy + nb.dy) * 0.5);
    const gl = gleamAt(Math.atan2((na.dy + nb.dy) * 0.5, (na.dx + nb.dx) * 0.5), sweep);
    const [rr, gg, bb] = rampAt(depthAt(midDist));
    c.strokeStyle = `rgba(${rr}, ${gg}, ${bb}, ${(0.16 + 0.14 * gl) * fade})`;
    c.lineWidth = Math.max(1, S * 0.0014);
    c.beginPath();
    c.moveTo(ax, ay);
    c.quadraticCurveTo(mx, my, bx, by);
    c.stroke();
  }

  // Primary parent -> child axonal pathways
  for (const n of nodes) {
    const p = n.parent === null ? null : nodes[n.parent];
    const sx = p ? cx + p.dx * S : cx;
    const sy = p ? cy + p.dy * S : cy;
    const ex = cx + n.dx * S;
    const ey = cy + n.dy * S;
    const mx = cx + n.ctrlDx * S;
    const my = cy + n.ctrlDy * S;
    const midX = (sx + ex) * 0.5;
    const midY = (sy + ey) * 0.5;
    const fade = textFade(midX, midY, geo);
    if (fade < 0.02) continue;
    const midDist = Math.hypot((midX - cx) / S, (midY - cy) / S);
    const gl = gleamAt(Math.atan2(midY - cy, midX - cx), sweep);
    const [rr, gg, bb] = rampAt(depthAt(midDist));

    // Soft outer axon glow
    c.strokeStyle = `rgba(${rr}, ${gg}, ${bb}, ${(0.12 + 0.08 * gl) * fade})`;
    c.lineWidth = Math.max(2, S * 0.0075);
    c.beginPath();
    c.moveTo(sx, sy);
    c.quadraticCurveTo(mx, my, ex, ey);
    c.stroke();

    // Crisp inner axon filament
    c.strokeStyle = `rgba(${rr}, ${gg}, ${bb}, ${(0.42 + 0.25 * gl) * fade})`;
    c.lineWidth = Math.max(1.2, S * 0.0018);
    c.beginPath();
    c.moveTo(sx, sy);
    c.quadraticCurveTo(mx, my, ex, ey);
    c.stroke();
  }

  // Outer dendrites
  for (const d of dendrites) {
    const n = nodes[d.nodeIdx];
    const sx = cx + n.dx * S;
    const sy = cy + n.dy * S;
    const ex = cx + d.ex * S;
    const ey = cy + d.ey * S;
    const fade = textFade(ex, ey, geo);
    if (fade < 0.02) continue;
    c.strokeStyle = withAlpha(CYAN_PULSE, 0.28 * fade);
    c.lineWidth = Math.max(1, S * 0.0011);
    c.beginPath();
    c.moveTo(sx, sy);
    c.lineTo(ex, ey);
    c.stroke();
    c.fillStyle = withAlpha(CYAN_PULSE, 0.45 * fade);
    c.beginPath();
    c.arc(ex, ey, Math.max(1.2, S * 0.0022), 0, TAU);
    c.fill();
  }

  // Resting node anchors
  for (const n of nodes) {
    const x = cx + n.dx * S;
    const y = cy + n.dy * S;
    const fade = textFade(x, y, geo);
    if (fade < 0.02) continue;
    const [rr, gg, bb] = rampAt(depthAt(n.rNorm));
    const col = `rgb(${rr}, ${gg}, ${bb})`;
    const r = n.size * S;
    gGlow(c, x, y, r * 3.0, col, 0.2 * fade);
    gGlow(c, x, y, r * 1.25, col, 0.65 * fade);
    c.fillStyle = withAlpha(CREAM, 0.82 * fade);
    c.beginPath();
    c.arc(x, y, Math.max(1.6, r * 0.48), 0, TAU);
    c.fill();
  }

  c.restore();
}

function drawCascade(
  c: Ctx,
  geo: Geometry,
  cx: number,
  cy: number,
  graph: CortexGraph,
  frame: number,
  dur: number,
) {
  const { S } = geo;
  const { nodes, cascade } = graph;
  const framesPerBeat = dur / BEATS_PER_LOOP;

  c.save();
  c.globalCompositeOperation = "screen";
  c.lineCap = "round";

  for (let k = 0; k < cascade.length; k++) {
    const hop = cascade[k];
    const at = k * framesPerBeat;
    const age = ageOf(frame, at, dur);

    const p = hop.from === null ? null : nodes[hop.from];
    const dst = nodes[hop.to];
    const sx = p ? cx + p.dx * S : cx;
    const sy = p ? cy + p.dy * S : cy;
    const ex = cx + dst.dx * S;
    const ey = cy + dst.dy * S;
    const mx = cx + hop.ctrlDx * S;
    const my = cy + hop.ctrlDy * S;

    const fade = textFade(ex, ey, geo);
    if (fade < 0.02) continue;

    // Travelling synaptic pulse arriving on beat `k`
    const travelAge = ageOf(frame, at - SIGNAL_TRAVEL, dur);
    const progress = EASE.inOut(clamp01(travelAge / SIGNAL_TRAVEL));
    const linger =
      travelAge <= SIGNAL_TRAVEL ? 1 : Math.exp(-(travelAge - SIGNAL_TRAVEL) / SIGNAL_DECAY);

    if (progress > 0 && linger > 0.02 && travelAge < SIGNAL_TRAVEL + SIGNAL_DECAY * 4) {
      const steps = 28;
      const head = Math.max(1, Math.round(steps * progress));
      const quad = (t: number): [number, number] => {
        const u = 1 - t;
        return [u * u * sx + 2 * u * t * mx + t * t * ex, u * u * sy + 2 * u * t * my + t * t * ey];
      };
      for (let i = 1; i <= head; i++) {
        const [x0, y0] = quad(((i - 1) / steps) * progress);
        const [x1, y1] = quad((i / steps) * progress);
        const s = i / head;
        const A = linger * (0.28 + 0.72 * s * s) * fade;
        const [rr, gg, bb] = rampAt(depthAt(dst.rNorm) * s);
        c.strokeStyle = s > 0.88 ? withAlpha("#ffffff", A) : `rgba(${rr}, ${gg}, ${bb}, ${A})`;
        c.lineWidth = Math.max(1.5, S * (0.002 + 0.003 * s));
        c.beginPath();
        c.moveTo(x0, y0);
        c.lineTo(x1, y1);
        c.stroke();
      }
      if (progress < 1) {
        const [hx, hy] = quad(progress);
        gGlow(c, hx, hy, S * 0.026, CYAN_PULSE, 0.45 * fade);
        gGlow(c, hx, hy, S * 0.009, "#ffffff", 0.9 * fade);
      }
    }

    // Destination cortical node bloom + expanding ring
    const rise = EASE.out(clamp01(age / BLOOM_ATTACK));
    const fall = Math.exp(-age / BLOOM_DECAY);
    const bloom = rise * fall;
    if (bloom > 0.01) {
      const [rr, gg, bb] = rampAt(depthAt(dst.rNorm));
      const col = `rgb(${rr}, ${gg}, ${bb})`;
      gGlow(c, ex, ey, S * (0.026 + 0.072 * bloom), col, 0.85 * bloom * fade);
      gGlow(c, ex, ey, S * (0.01 + 0.024 * bloom), "#ffffff", 0.92 * bloom * fade);

      const ringR = S * (0.008 + 0.052 * (1 - fall));
      c.strokeStyle = withAlpha(dst.layer === 2 ? CYAN_PULSE : CREAM, 0.85 * fall * fade);
      c.lineWidth = Math.max(1.2, S * 0.0022 * (0.3 + fall));
      c.beginPath();
      c.arc(ex, ey, ringR, 0, TAU);
      c.stroke();
    }
  }

  c.restore();
}

function drawSoma(c: Ctx, geo: Geometry, cx: number, cy: number, pulse: number, breath: number) {
  const { S } = geo;
  const somaR = S * 0.058;
  const swell = 1 + 0.12 * pulse + 0.04 * breath;

  c.save();
  c.globalCompositeOperation = "screen";

  gGlow(c, cx, cy, somaR * 2.8 * swell, AMBER, 0.28 + 0.18 * pulse);
  gGlow(c, cx, cy, somaR * 1.45 * swell, AMBER_BRIGHT, 0.55 + 0.25 * pulse);
  gGlow(c, cx, cy, somaR * 0.72 * swell, "#fff3d0", 0.85);
  gGlow(c, cx, cy, somaR * 0.34 * swell, "#ffffff", 1.0);

  // Fine organelle rings inside the soma
  for (let i = 0; i < 3; i++) {
    const r = somaR * (0.72 - i * 0.17) * (1 + 0.025 * breath);
    c.strokeStyle = withAlpha(CREAM, 0.34 - i * 0.08);
    c.lineWidth = Math.max(1, S * 0.0014);
    c.beginPath();
    c.arc(cx, cy, r, 0, TAU);
    c.stroke();
  }

  c.restore();
}

export function drawCortex(c: Ctx, geo: Geometry, { frame: rawFrame, dur, seed = 280 }: CortexFrame) {
  const { W, H } = geo;
  const cx = W * CENTRE_X;
  const cy = H * CENTRE_Y;

  // Raw frame drives every periodic quantity directly (never pre-folded mod dur)
  // so LoopCheck frame `dur` vs frame `0` is a genuine closure test.
  const t = rawFrame / dur;
  const framesPerBeat = dur / BEATS_PER_LOOP;
  const beatPhase = (rawFrame % framesPerBeat) / framesPerBeat;
  const pulse = Math.exp(-4 * beatPhase);
  const breath = Math.sin(TAU * 2 * t);
  const sweep = -Math.PI / 2 + TAU * t;
  // Advance 2 major ticks (2/25 rev) per loop -> 2/625 rev per beat (avoids wagon-wheel)
  const ringRot = t * (TAU / 25) * 2;

  const graph = buildGraph(seed);

  drawBodyGlow(c, geo, cx, cy, pulse);
  drawCorticalRing(c, geo, cx, cy, ringRot, sweep);
  drawStaticNetwork(c, geo, cx, cy, graph, sweep);
  drawCascade(c, geo, cx, cy, graph, rawFrame, dur);
  drawSoma(c, geo, cx, cy, pulse, breath);
}
