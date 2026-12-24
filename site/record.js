// The Flackey record in the dark, one lamp, one take. A single canvas lies behind the
// whole page, and scrolling flies the camera over the record: from the opening
// close-up out across the grooves, down to a needle's height for the lossless check,
// along the rim, and up over the label, where the download is printed.
//
// The photo of the record has its studio light and its white table baked in, so it
// cannot simply be put on black. This relights it instead. Only the record's own
// surface is taken from the photo (the label, the grooves, the gaps between
// tracks, with the photographed glare divided out), it is laid flat in front of a
// camera, and the lamp's reflection is worked out per pixel the way concentric
// grooves really reflect: as a fan that stays with the lamp while the record turns
// under it. Outside the record nothing is drawn at all, so there is no edge to hide.
//
// Text stays readable by construction: a small map of where the page has words holds
// the light under them below a fixed level. While the page is still, the record keeps
// turning slowly at a low frame rate. With reduced motion each stretch of the page
// gets its own still of the same record, which scrolls with it. Without WebGL 2 the
// CSS record shows.
{
  const photo = document.querySelector("#opening-shot img");
  const room = document.querySelector(".room");
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;

  const VERTEX = `#version 300 es
    void main() {
      vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
      gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
    }`;

  const FRAGMENT = `#version 300 es
    precision highp float;
    uniform sampler2D photo;
    uniform vec2 size;      // canvas, in pixels
    uniform vec2 centre;    // where the spindle sits on screen, in heights from the middle
    uniform vec3 eye;       // camera position; the record is the unit disc at z = 0
    uniform mat3 view;      // camera right, up, forward
    uniform float lens;     // tangent of the half field of view, doubled
    uniform float spin;     // how far the record has turned
    uniform vec3 lamp;      // lamp position
    uniform float power;    // lamp brightness
    uniform float keyhole;  // light through the keyhole
    uniform float grain;    // changes every frame
    uniform sampler2D words; // where the page has text, blurred: 1 under small type
    uniform vec2 sheet;     // where this screen starts on that map, and how much it covers
    uniform float focus;    // distance the lens is focused at
    uniform float printed;  // 1 with the label's print and keyhole, 0 for a blank label
    uniform float open;     // light that reaches grooves the lamp's reflection misses
    out vec4 colour;

    const vec2 HUB = vec2(626.5, 622.5) / 1254.0; // spindle, in the photo
    const float RIM = 592.0 / 1254.0;             // record radius, in the photo
    const float LABEL = 0.404;                    // label radius, record = 1

    float hash(float n) { return fract(sin(n * 127.1) * 43758.5453); }
    float hash2(vec2 p) {
      vec3 q = fract(vec3(p.xyx) * 0.1031);
      q += dot(q, q.yzx + 33.33);
      return fract((q.x + q.y) * q.z);
    }
    float ripple(float x) { // smooth 1D noise, 0..1
      float i = floor(x), f = fract(x);
      return mix(hash(i), hash(i + 1.0), f * f * (3.0 - 2.0 * f));
    }
    float grey(vec2 q, float lod) {
      return dot(textureLod(photo, HUB + vec2(q.x, -q.y) * RIM, lod).rgb, vec3(0.3, 0.59, 0.11));
    }
    // The keyhole of the Flackey mark, as a distance: a round head on a flared foot.
    float keyholeAt(vec2 q) {
      float head = length(q - vec2(0.0, 0.022)) - 0.030;
      float flare = mix(0.019, 0.034, clamp((0.022 - q.y) / 0.076, 0.0, 1.0));
      float foot = max(abs(q.x) - flare, max(q.y - 0.022, -q.y - 0.054));
      return min(head, foot);
    }

    // Long marks that follow the grooves, so that a turning record is seen to turn.
    float wear(float turn, float r) {
      vec2 at = vec2(turn * 96.0, r * 120.0), i = floor(at), f = at - i;
      f = f * f * (3.0 - 2.0 * f);
      vec2 x = mod(vec2(i.x, i.x + 1.0), 96.0);
      return mix(mix(hash2(vec2(x.x, i.y)), hash2(vec2(x.y, i.y)), f.x),
                 mix(hash2(vec2(x.x, i.y + 1.0)), hash2(vec2(x.y, i.y + 1.0)), f.x), f.y);
    }

    // What is recorded in groove number id: how far it swings, and how steeply.
    vec2 groove(float turn, float id) {
      float loud = 0.25 + 0.75 * ripple(turn * 26.0 + id * 0.35);
      vec2 sum = vec2(0.0);
      for (float k = 0.0; k < 3.0; k++) {
        float rate = 420.0 * (1.0 + k * 1.63);
        float phase = turn * rate + hash(id + k * 31.0) * 6.2832;
        float size = 0.085 / (1.0 + k * 0.9);
        sum += vec2(sin(phase) * size, cos(phase) * size * 1.7);
      }
      return sum * loud;
    }

    void main() {
      vec2 at = (gl_FragCoord.xy - 0.5 * size) / size.y - centre;
      // The lamp is held off the words, as with a card on a set, and grooves behind them
      // go out of focus.
      vec2 page = vec2(gl_FragCoord.x / size.x, sheet.x + (1.0 - gl_FragCoord.y / size.y) * sheet.y);
      float shade = texture(words, page).r;
      vec3 ray = normalize(view * vec3(at * lens, 1.0));
      vec3 light = vec3(0.0);

      float reach = -eye.z / min(ray.z, -0.001);
      vec2 p = eye.xy + ray.xy * reach;
      float r = length(p);
      float px = fwidth(r);

      if (ray.z < -0.001) {
        // Everything nearer or further than the focus goes soft.
        float blur = clamp(abs(reach - focus) / focus - 0.10, 0.0, 1.0);
        float edge = px + blur * 0.02;
        float disc = 1.0 - smoothstep(1.0 - edge, 1.0 + edge * 0.4, r);

        if (disc > 0.0) {
          float c = cos(spin), s = sin(spin);
          vec2 q = mat2(c, -s, s, c) * p; // on the record, turning with it
          float lod = log2(max(px * RIM * 1254.0, 1.0)) + blur * 4.0;

          vec3 toEye = normalize(eye - vec3(p, 0.0));
          vec3 toLamp = lamp - vec3(p, 0.0);
          float far = dot(toLamp, toLamp);
          toLamp *= inversesqrt(far);
          vec3 bisector = normalize(toEye + toLamp);
          float pool = power / pow(0.62 + far, 1.55); // the lamp's pool of light, falling off

          vec2 outward = p / max(r, 1e-4);
          float along = dot(bisector.xy, vec2(-outward.y, outward.x));
          float across = dot(bisector.xy, outward);

          // Grooves. Each has its own small error of angle, which is what frays the
          // edges of the reflection; tracks differ in how loud they were cut.
          float n = r * 330.0;
          float seen = (1.0 - smoothstep(0.25, 0.85, px * 330.0)) * (1.0 - blur) * (1.0 - 0.3 * shade);
          float fray = (ripple(n) - 0.5) * 0.085 * seen + (ripple(r * 74.0) - 0.5) * 0.030;
          float cut = mix(1.0, 0.35 + 1.3 * ripple(n + 40.0), seen);
          float track = 0.82 + 0.36 * ripple(r * 31.0 + 3.0);
          float a = along + fray;
          float sharp = exp(-a * a / 0.0042) * exp(-across * across / 0.42);
          float broad = exp(-a * a / 0.034) * exp(-across * across / 0.55);
          // The photo's own surface: detail over its local average, so no baked glare.
          float local = grey(q, 5.0);
          float skin = clamp(grey(q, lod) / max(local, 0.08), 0.55, 1.5);
          skin = mix(skin, 1.0, smoothstep(0.47, 0.42, r));
          float turn = atan(q.y, q.x);
          float metal = (sharp * 3.4 + broad * 0.26 + 0.004) * cut * track * skin * skin;
          float haze = exp(-a * a / 0.20) * exp(-across * across / 0.9);
          float marks = mix(1.0, 0.45 + 1.1 * wear(turn / 6.28318, r), min(open * 6.0, 1.0));
          metal = metal * mix(1.0, marks, 0.6) + open * (0.16 + haze) * cut * track * skin * marks;
          float close_ = (1.0 - smoothstep(0.16, 0.5, px * 330.0)) * (1.0 - blur * 0.8) * (1.0 - smoothstep(0.10, 0.30, eye.z));
          if (close_ > 0.001) {
            // A groove from close by: a V cut whose two walls face the lamp in turn,
            // and which swings from side to side with the sound pressed into it.
            float id = floor(n);
            vec2 swing = groove(turn, id);
            float d = fract(n) - 0.5 - swing.x;
            float half_ = 0.30 + 0.07 * hash(id + 9.0);
            float soften = 0.03 + px * 330.0 + blur * 0.5;
            float wall = 1.0 - smoothstep(half_ - soften, half_ + soften, abs(d));
            float side = clamp(d / (soften + 0.05), -1.0, 1.0);
            float lean = along + swing.y + (ripple(turn * 9000.0 + id * 7.0) - 0.5) * 0.02;
            float tilt = across - side * 0.34;
            float cutWall = exp(-lean * lean / 0.016) * exp(-tilt * tilt / 0.09);
            float land = exp(-dot(bisector.xy, bisector.xy) / 0.02) * 0.5 + 0.006;
            float close = mix(land, cutWall * 2.6 + 0.004, wall);
            close *= 1.0 - 0.8 * exp(-pow(d / 0.045, 2.0)); // the bottom of the V stays dark
            metal = mix(metal, close * track, close_);
          }
          // Tungsten where the lamp hits squarely, cooler where it only grazes.
          vec3 warm = vec3(1.0, 0.86, 0.70), cool = vec3(0.70, 0.82, 1.0);
          vec3 tint = mix(cool, warm, smoothstep(0.02, 0.60, sharp + broad * 0.35));
          vec3 record = tint * metal * pool;
          // The raised bead at the rim, and the shadow just inside it.
          float bead = exp(-pow((r - 0.988) / (0.0045 + edge), 2.0));
          record *= 1.0 - 0.75 * exp(-pow((r - 0.966) / 0.010, 2.0));
          record += warm * bead * pool * (0.10 + 1.3 * broad);

          // The label: paper black, with the printed name kept crisp when enlarged.
          float ink = mix(0.09, grey(q, max(lod - 0.6, 0.0)), printed * smoothstep(0.075, 0.11, length(q)));
          float soft = clamp(px * RIM * 1254.0 * 0.35 + blur * 0.3, 0.10, 0.3);
          float print = smoothstep(0.46 - soft, 0.46 + soft, ink);
          float facing = max(toLamp.z, 0.0);
          float sheen = pow(max(bisector.z, 0.0), 24.0);
          vec3 paper = pool * (vec3(1.0, 0.94, 0.86) * facing * (0.12 * ink + 0.80 * print) + warm * sheen * 0.03);
          float onLabel = 1.0 - smoothstep(LABEL - px - blur * 0.01, LABEL + px + blur * 0.01, r);
          light = mix(record, paper, onLabel);
          light += warm * pool * 0.22 * exp(-pow((r - LABEL) / (0.0022 + px), 2.0)) * (0.2 + broad);

          // Light through the keyhole, and what little of it spills on the paper.
          float hole = keyholeAt(q) + 9.0 * (1.0 - printed);
          vec3 beyond = vec3(1.0, 0.93, 0.82) * keyhole;
          light = mix(light, beyond * 1.6, 1.0 - smoothstep(-px, px, hole));
          float spill = max(length(vec2(q.x, q.y - clamp(q.y, -0.034, 0.022))) - 0.026, 0.0);
          light += beyond * (0.11 * exp(-spill * 55.0) + 0.020 * exp(-spill * 11.0)) * onLabel;
          light *= disc;
        }
      }

      light = mix(light, dot(light, vec3(0.3, 0.59, 0.11)) * vec3(0.86, 0.96, 1.12), 0.7 * shade);
      light *= 1.0 - 0.7 * shade;

      // Film response: a long shoulder, so the glare rolls off instead of clipping.
      light = (light * (2.51 * light + 0.03)) / (light * (2.43 * light + 0.59) + 0.14);
      light = pow(clamp(light, 0.0, 1.0), vec3(1.0 / 2.2));
      // However bright the lamp gets, behind text it stops at a level the text can take
      // (WCAG AA): it still moves there, only never past that.
      float peak = max(light.r, max(light.g, light.b)) / mix(1.0, 0.22, shade);
      light *= mix(1.0, inversesqrt(1.0 + peak * peak), smoothstep(0.0, 0.25, shade));
      // A little grain, which also keeps the dark gradients from banding.
      float g = hash2(gl_FragCoord.xy + grain) - 0.5;
      float lum = dot(light, vec3(0.333));
      light += g * (0.006 + 0.045 * lum * (1.0 - lum)) * step(0.0005, lum);
      colour = vec4(light, 1.0);
    }`;

  const NAMES = [
    "photo", "size", "centre", "eye", "view", "lens", "spin", "lamp", "power", "keyhole",
    "grain", "words", "sheet", "focus", "printed", "open",
  ];
  const build = (gl) => {
    const program = gl.createProgram();
    for (const [type, source] of [[gl.VERTEX_SHADER, VERTEX], [gl.FRAGMENT_SHADER, FRAGMENT]]) {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      gl.attachShader(program, shader);
    }
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) return null;
    gl.useProgram(program);
    gl.bindVertexArray(gl.createVertexArray());
    gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, gl.RGBA, gl.UNSIGNED_BYTE, photo);
    gl.generateMipmap(gl.TEXTURE_2D);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    // From here on unit 1 stays active: it holds the map of the words.
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
    for (const [name, value] of [
      [gl.TEXTURE_MIN_FILTER, gl.LINEAR],
      [gl.TEXTURE_MAG_FILTER, gl.LINEAR],
      [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE],
      [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE],
    ])
      gl.texParameteri(gl.TEXTURE_2D, name, value);
    gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
    const at = Object.fromEntries(NAMES.map((name) => [name, gl.getUniformLocation(program, name)]));
    gl.uniform1i(at.photo, 0);
    gl.uniform1i(at.words, 1);
    return at;
  };

  const clamp01 = (n) => Math.min(1, Math.max(0, n));
  const mix = (a, b, u) => a + (b - a) * u;
  const ease = (t, from, to) => {
    const u = clamp01((t - from) / (to - from));
    return u * u * u * (u * (u * 6 - 15) + 10);
  };

  // ---- The camera ----
  // A frame is a flat list of numbers, so that any two can be blended. Lengths are in
  // record radii, the record lying at z = 0 with its spindle in the middle; cx, cy say
  // where the lens is centred, in screen heights from the middle of the screen.
  // Height, lens and focus are kept as logarithms: a zoom then looks even.
  const KEYS = [
    "x", "y", "height", "tilt", "roll", "cx", "cy", "lens", "lampX", "lampY", "lampZ",
    "power", "open", "focus", "keyhole", "printed", "turn",
  ];
  const axes = (f) => {
    const ct = Math.cos(f.tilt);
    const st = Math.sin(f.tilt);
    const cr = Math.cos(f.roll);
    const sr = Math.sin(f.roll);
    return [cr, ct * sr, st * sr, -sr, ct * cr, st * cr, 0, st, -ct]; // right, up, forward
  };
  // The point of the record seen at (sx, sy) on the screen.
  const under = (f, sx, sy, a = axes(f)) => {
    const lens = Math.exp(f.lens);
    const u = (sx - f.cx) * lens;
    const v = (sy - f.cy) * lens;
    const ray = [0, 1, 2].map((i) => a[i] * u + a[i + 3] * v + a[i + 6]);
    const reach = Math.exp(f.height) / Math.max(-ray[2], 0.001);
    return [f.x + ray[0] * reach, f.y + ray[1] * reach, reach];
  };
  // How much of the lamp's reflection reaches that point (as `broad` in the shader).
  const glow = (f, [px, py]) => {
    const r = Math.hypot(px, py);
    if (r > 1 || r < 0.404) return 0;
    const unit = (v) => v.map((n) => n / Math.hypot(...v));
    const toEye = unit([f.x - px, f.y - py, Math.exp(f.height)]);
    const lamp = [f.lampX - px, f.lampY - py, f.lampZ];
    const half = unit(unit(lamp).map((n, i) => n + toEye[i]));
    const along = (half[1] * px - half[0] * py) / r;
    return (Math.exp((-along * along) / 0.034) * f.power) / (0.62 + Math.hypot(...lamp) ** 2) ** 1.55;
  };

  // A place on the way: look at this point of the record, from this far, and hang the
  // lamp so that its reflection crosses the screen at `band` (x from -1 to 1 across,
  // y in heights from the middle).
  const place = (aspect, { look, away, tilt, roll = 0, band, power, open = 0.04, printed = 0, lens = 0.94, reach = 0.35, rise = 0.8, turn = -0.05 }) => {
    const f = {
      x: look[0],
      y: look[1] - Math.sin(tilt) * away,
      height: Math.log(Math.cos(tilt) * away),
      tilt,
      roll,
      cx: 0,
      cy: 0,
      lens: Math.log(lens),
      // On a narrow screen there is text nearly everywhere, so the lamp is turned down.
      power: power * mix(1, 0.72, clamp01((1.25 - aspect) / 0.6)),
      open,
      focus: Math.log(away),
      keyhole: printed,
      printed,
      turn,
    };
    const [px, py] = under(f, (band[0] * aspect) / 2, band[1]);
    const r = Math.hypot(px, py) || 1;
    const away2 = [f.x - px, f.y - py, Math.exp(f.height)];
    const slant = (away2[0] * py - away2[1] * px) / r / Math.hypot(...away2);
    const side = (slant * Math.hypot(reach, rise)) / Math.sqrt(1 - slant * slant);
    f.lampX = px + (px / r) * reach - (py / r) * side;
    f.lampY = py + (py / r) * reach + (px / r) * side;
    f.lampZ = rise;
    return f;
  };

  const page = { width: 1, height: 1, length: 1, scroll: 0, label: { x: 0, y: 0, radius: 1, printed: 1 } };

  // The opening: the keyhole lights up, the lamp swings in over the grooves and the
  // camera settles, all in the first five seconds. Tall screens look down on the record
  // from higher up and keep it near the top. It leaves with the headline as the page moves.
  const TAKE = 5.2;
  const opening = (aspect, t) => {
    const tall = clamp01((1.25 - aspect) / 0.6);
    const settle = ease(t, 0, TAKE);
    const tilt = mix(0.92, 0.74, settle) - 0.1 * tall;
    const away = mix(1.02, 1.22, settle) + 0.34 * tall;
    const swing = ease(t, 0.3, 4.4);
    const angle = mix(mix(-1.75, -1.0, tall), 0.62, swing);
    return {
      x: 0,
      y: -Math.sin(tilt) * away,
      height: Math.log(Math.cos(tilt) * away),
      tilt,
      roll: mix(-0.34, -0.21, settle),
      cx: aspect * mix(0.215, 0.09, tall),
      cy: mix(0.165, 0.225, tall) + (0.9 * page.scroll) / page.height,
      lens: Math.log(mix(0.94, 1.5, tall)),
      lampX: Math.cos(angle) * 1.45,
      lampY: Math.sin(angle) * 1.45,
      lampZ: mix(0.34, 0.86, swing),
      power: 4.2 * ease(t, 0.3, 2.0),
      open: 0,
      focus: Math.log(away),
      keyhole: ease(t, 0.05, 0.9),
      printed: 1,
      turn: -0.105,
    };
  };

  // Down among the grooves, close enough to see the sound in them.
  const needle = (x, angle) => ({
    x,
    y: -0.86,
    height: Math.log(0.075),
    tilt: 1.05,
    roll: -0.42,
    cx: 0,
    cy: 0,
    lens: Math.log(0.9),
    lampX: Math.cos(angle) * 1.2,
    lampY: Math.sin(angle) * 1.2,
    lampZ: 0.5,
    power: 3,
    open: 0,
    focus: Math.log(0.16),
    keyhole: 0,
    printed: 0,
    turn: -0.004,
  });

  // Straight above the label, which lies exactly where the page has .record-label and
  // moves with it, so the words and the record always agree.
  const label = (angle) => (page) => ({
    x: 0,
    y: 0,
    height: Math.log(3),
    tilt: 0,
    roll: 0,
    cx: (page.label.x - page.width / 2) / page.height,
    cy: (page.scroll + page.height / 2 - page.label.y) / page.height,
    lens: Math.log((0.404 * page.height) / (page.label.radius * 3)),
    lampX: Math.cos(angle) * 1.5,
    lampY: Math.sin(angle) * 1.5,
    lampZ: 0.9,
    power: 3.8,
    open: 0.01,
    focus: Math.log(3),
    keyhole: page.label.printed,
    printed: page.label.printed,
    turn: -0.06,
  });

  // The way across the record: [what is in the middle of the screen, how far down that
  // element, the frame].
  const WAY = [
    ["#film", 0.5, { look: [-0.1, -0.64], away: 1.05, tilt: 0.6, roll: -0.3, band: [-0.84, 0.05], power: 3.4, printed: 1 }],
    ["#sources", 0.7, { look: [-0.24, -0.66], away: 0.95, tilt: 0.6, roll: -0.44, band: [0.72, -0.05], power: 3.4 }],
    [".wn-grid", 0.4, { look: [-0.36, -0.56], away: 0.86, tilt: 0.52, roll: -0.2, band: [0.5, 0.36], power: 2.8 }],
    ["#playlist-demo", 0.35, { look: [-0.2, -0.68], away: 0.8, tilt: 0.62, roll: 0.16, band: [0.2, 0.2], power: 3.6 }],
    ["#choose-demo", 0.3, { look: [0.06, -0.74], away: 0.72, tilt: 0.7, roll: 0.34, band: [0.72, 0.2], power: 3.6 }],
    [".steps", 0.4, { look: [0.12, -0.74], away: 0.5, tilt: 0.86, roll: 0.02, band: [0.4, 0.3], power: 2.8 }],
    [".check-head", 0.42, needle(0, 1.62)],
    [".ix-stage", 0.5, needle(0.05, 1.2)],
    [".verdicts", 0.7, { look: [0.3, -0.68], away: 0.5, tilt: 0.8, roll: -0.5, band: [0.72, 0], power: 2.8 }],
    ["#about", 0.42, { look: [0.62, -0.5], away: 0.62, tilt: 0.56, roll: -0.56, band: [-0.42, -0.16], power: 2.5, open: 0.06 }],
    ["#help", 0.42, { look: [0.72, -0.36], away: 0.76, tilt: 0.5, roll: -0.4, band: [0.3, 0.3], power: 2.6, open: 0.06 }],
    ["#release-notes", 0.4, { look: [0.62, 0.22], away: 0.9, tilt: 0.3, roll: -0.2, band: [0.3, -0.42], power: 2, narrow: { look: [0.06, 0.8], tilt: 0.24, roll: 0, band: [0.7, 0] } }],
    [".record-label", 0.5, label(1.3), 0.16],
    [".record-label", 0.5, label(0.8), -0.2],
    [".install", 0.12, { look: [-0.2, -0.66], away: 1.0, tilt: 0.36, roll: 0.3, band: [0.9, 0.12], power: 2.2, open: 0.05 }],
    [".install", 0.6, { look: [-0.06, -0.64], away: 0.9, tilt: 0.42, roll: 0.16, band: [0.92, -0.08], power: 2.1, open: 0.05 }],
    ["footer", 1, { look: [0.1, -0.66], away: 0.9, tilt: 0.5, roll: 0.05, band: [0.8, 0.05], power: 2.4, narrow: { look: [0.1, -0.8] } }],
  ];

  let stops = []; // { at: scroll position, frame: fixed or a function of the page }

  // Where the camera is when the page has scrolled to s. A monotone cubic, so it keeps
  // moving through each stop and never swings past one.
  const frameAt = (s, first) => {
    const frame = (i) => {
      const stop = stops[Math.min(stops.length - 1, Math.max(0, i))];
      return i <= 0 ? first : typeof stop.frame === "function" ? stop.frame(page) : stop.frame;
    };
    let i = 0;
    while (i < stops.length - 2 && s > stops[i + 1].at) i++;
    const [before, a, b, after] = [i - 1, i, i + 1, i + 2].map(frame);
    const where = (n) => stops[Math.min(stops.length - 1, Math.max(0, n))].at;
    const span = Math.max(1, where(i + 1) - where(i));
    const u = clamp01((s - where(i)) / span);
    const out = {};
    for (const key of KEYS) {
      const rise = (b[key] - a[key]) / span;
      const into = i > 0 ? (a[key] - before[key]) / Math.max(1, where(i) - where(i - 1)) : 0;
      const outOf = i + 2 < stops.length ? (after[key] - b[key]) / Math.max(1, where(i + 2) - where(i + 1)) : 0;
      const bend = (p, q) => (p * q > 0 ? (2 * p * q) / (p + q) : 0);
      const m0 = bend(into, rise) * span;
      const m1 = bend(rise, outOf) * span;
      const u2 = u * u;
      const u3 = u2 * u;
      out[key] =
        a[key] * (2 * u3 - 3 * u2 + 1) + m0 * (u3 - 2 * u2 + u) + b[key] * (3 * u2 - 2 * u3) + m1 * (u3 - u2);
    }
    return out;
  };

  // ---- The map of the words ----
  // One small grey picture of the whole page: how strictly the light has to be held
  // back at each place. Small type is 1, large type less; it fades out around them.
  const mapWords = (gl) => {
    const near = page.width < 800 ? 9 : 16;
    const w = Math.ceil(page.width / near);
    const h = Math.min(4096, Math.ceil(page.length / near));
    const across = page.width / w;
    const down = page.length / h;
    // While the page scrolls the words run a frame or two ahead of this picture, so the
    // light is held back for some way above and below them as well.
    const spare = page.width < 800 ? 6 : 5;
    let map = new Float32Array(w * h);
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    const seen = new Map();
    while (walk.nextNode()) {
      const node = walk.currentNode;
      if (!node.data.trim()) continue;
      const parent = node.parentElement;
      if (!seen.has(parent)) {
        // Words inside something opaque have their own background, and a closed panel
        // still reports where its words would be, on top of whatever follows it.
        const own = parent.closest("details:not([open]) > :not(summary), script, style, .skip-link, .app-demo, .wn-art, .ix-stage, .film-frame, .button, .gk-sheet, .ss-sheet");
        const style = own ? null : getComputedStyle(parent);
        const large = style && (parseFloat(style.fontSize) >= 28);
        seen.set(parent, own ? 0 : large ? 0.68 : 1);
      }
      const hold = seen.get(parent);
      if (!hold) continue;
      range.selectNodeContents(node);
      for (const box of range.getClientRects()) {
        if (box.width < 2) continue;
        const x0 = Math.max(0, Math.floor(box.left / across) - 4);
        const x1 = Math.min(w, Math.ceil(box.right / across) + 4);
        const y0 = Math.max(0, Math.floor((box.top + scrollY) / down) - spare);
        const y1 = Math.min(h, Math.ceil((box.bottom + scrollY) / down) + spare);
        for (let y = y0; y < y1; y++)
          for (let x = x0; x < x1; x++) if (map[y * w + x] < hold) map[y * w + x] = hold;
      }
    }
    const blur = (stride, length, lines, step, reach) => {
      const next = new Float32Array(map.length);
      for (let line = 0; line < lines; line++) {
        const at = (i) => line * step + Math.min(length - 1, Math.max(0, i)) * stride;
        let sum = 0;
        for (let i = -reach; i <= reach; i++) sum += map[at(i)];
        for (let i = 0; i < length; i++) {
          next[at(i)] = sum / (2 * reach + 1);
          sum += map[at(i + reach + 1)] - map[at(i - reach)];
        }
      }
      map = next;
    };
    // Three box blurs each way come out as one soft round one.
    const soften = (reach) => {
      for (let pass = 0; pass < 3; pass++) {
        blur(1, w, h, w, reach);
        blur(w, h, w, 1, reach);
      }
      return map;
    };
    // The first leaves nine tenths at the end of a line, which is made whole again; the
    // second is a wide, faint shoulder, so the light falls off long before the words.
    const strict = soften(2);
    const wide = soften(6);
    const both = Uint8Array.from(strict, (v, i) => Math.min(1, Math.max(v * 1.18, wide[i] * 0.9)) * 255);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.R8, w, h, 0, gl.RED, gl.UNSIGNED_BYTE, both);
  };

  // ---- Drawing ----
  const lampAt = [0, 0, 0];
  const draw = (gl, at, f, { spin, grain, top, span }) => {
    const { width, height } = gl.canvas;
    lampAt[0] = f.lampX;
    lampAt[1] = f.lampY;
    lampAt[2] = f.lampZ;
    gl.uniformMatrix3fv(at.view, false, axes(f));
    gl.uniform3f(at.eye, f.x, f.y, Math.exp(f.height));
    gl.uniform2f(at.size, width, height);
    gl.uniform2f(at.centre, f.cx, f.cy);
    gl.uniform3fv(at.lamp, lampAt);
    gl.uniform1f(at.grain, grain);
    gl.uniform2f(at.sheet, top / page.length, span / page.length);
    gl.uniform1f(at.spin, spin);
    gl.uniform1f(at.lens, Math.exp(f.lens));
    gl.uniform1f(at.focus, Math.exp(f.focus));
    for (const name of ["power", "keyhole", "printed", "open"]) gl.uniform1f(at[name], f[name]);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  };

  const measure = (canvas) => {
    page.width = canvas.clientWidth;
    page.height = canvas.clientHeight;
    page.length = document.documentElement.scrollHeight;
    page.scroll = scrollY;
    const aspect = page.width / page.height;
    const on = document.querySelector(".record-label");
    if (on) {
      const box = on.getBoundingClientRect();
      page.label = {
        x: box.left + box.width / 2,
        y: box.top + box.height / 2 + scrollY,
        radius: box.width / 2,
        printed: getComputedStyle(on).getPropertyValue("--printed").trim() === "0" ? 0 : 1,
      };
    }
    const end = Math.max(1, page.length - innerHeight);
    stops = [{ at: 0 }];
    for (const [name, down, frame, lift = 0] of WAY) {
      const node = document.querySelector(name);
      const box = node?.getBoundingClientRect();
      if (!box?.height) continue;
      const middle = box.top + scrollY + box.height * down - page.height * (0.5 + lift);
      const last = stops[stops.length - 1].at;
      // On a phone the label is printed at the download, and stays so as it leaves.
      const printed = stops.some((stop) => stop.label) ? page.label.printed : frame.printed;
      stops.push({
        at: Math.max(last + 1, Math.min(end, middle)),
        frame: typeof frame === "function" || frame.focus ? frame : place(aspect, { ...frame, ...(aspect < 0.8 && frame.narrow), printed }),
        label: typeof frame === "function",
      });
    }
  };

  const start = () => {
    const canvas = still ? document.createElement("canvas") : room.querySelector("canvas");
    const gl = canvas.getContext("webgl2", { alpha: false, antialias: false });
    let at = null;
    try {
      at = gl && build(gl);
    } catch {
      // A photo the browser will not hand to WebGL (the page opened from disk): keep the stills.
    }
    if (!at) return;
    (still ? stills : film)(canvas, gl, at);
  };

  // ---- In motion ----
  const film = (canvas, gl, at) => {
    let quality = 1;
    const panes = [...document.querySelectorAll(".app-demo, .ix-stage")].map((node) => {
      const lights = ["top", "bottom"].map((edge) => {
        const light = document.createElement("i");
        light.className = `glint glint-${edge}`;
        node.append(light);
        return light;
      });
      return { node, lights };
    });
    const layout = () => {
      measure(canvas);
      // Two and a half million pixels are enough for something this soft.
      const dpr = Math.min(devicePixelRatio || 1, page.width < 800 ? 2 : 1.5, Math.sqrt(2.5e6 / (page.width * page.height))) * quality;
      const w = Math.max(1, Math.round(page.width * dpr));
      const h = Math.max(1, Math.round(page.height * dpr));
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
        gl.viewport(0, 0, w, h);
      }
      for (const pane of panes) {
        const box = pane.node.getBoundingClientRect();
        pane.left = box.left;
        pane.width = box.width;
        pane.edges = [box.top + scrollY, box.bottom + scrollY];
      }
      mapWords(gl);
    };

    // The edges of the app's windows catch the light where its reflection passes them.
    const catchLight = (f) => {
      const a = axes(f);
      for (const { left, width, edges, lights } of panes) {
        if (edges[1] < page.scroll - 60 || edges[0] > page.scroll + page.height + 60) continue;
        edges.forEach((edge, n) => {
          const sy = 0.5 - (edge - page.scroll) / page.height;
          let most = 0;
          let sum = 0;
          let where = 0;
          for (let i = 0; i <= 16; i++) {
            const x = left + (width * i) / 16;
            const g = glow(f, under(f, (x - page.width / 2) / page.height, sy, a));
            most = Math.max(most, g);
            sum += g * g;
            where += g * g * (x - left);
          }
          lights[n].style.transform = `translate3d(${sum ? where / sum : width / 2}px, 0, 0)`;
          lights[n].style.opacity = Math.min(1, most * 0.55).toFixed(3);
        });
      }
    };

    // Milliseconds between frames while nobody scrolls. From a distance the drift is a few
    // pixels a frame even at the slower rate. Near enough to see single grooves, and while
    // the lamp follows the pointer, more moves, and it takes more frames to look smooth.
    const REST = { far: 70, near: 40 };
    let clock = scrollY > innerHeight * 0.6 ? TAKE : 0; // how far into the opening
    let time = 0;
    let spin = 0.446;
    let printSpin = null; // the label's own turn, so that its print arrives upright
    let s = scrollY;
    let last = null;
    let moved = 0;
    let slow = 0;
    let timer = 0;
    let request = 0;
    const lean = { x: 0, to: 0 };
    const wake = () => {
      clearTimeout(timer);
      timer = 0;
      request ||= requestAnimationFrame(tick);
    };
    const tick = (now) => {
      request = 0;
      if (document.hidden) return (last = null);
      const past = last === null ? 16 : Math.min(100, now - last);
      page.scroll = scrollY;
      if (Math.abs(page.scroll - s) > 0.4) moved = now;
      // The opening runs its course either way, but only takes every frame while it is on screen.
      const busy = (clock < TAKE && page.scroll < page.height) || now - moved < 500;
      // Hold the frame rate by giving up sharpness first, one step at a time.
      if (last !== null && busy && !timer) {
        slow = past > 24 ? slow + 1 : Math.max(0, slow - 0.25);
        if (slow > 14 && quality > 0.5) {
          quality -= 0.2;
          slow = 0;
          layout();
        }
      }
      last = now;
      clock = Math.min(TAKE, clock + past / 1000);
      time += past / 1000;
      // The camera follows the page like something with weight, not like a sticker.
      const step = (page.scroll - s) * (1 - Math.exp(-past / 110));
      s += step;
      lean.x += (lean.to - lean.x) * (1 - Math.exp(-past / 360));

      const f = frameAt(s, opening(page.width / page.height, clock));
      const near = Math.min(1, Math.exp(f.height) / 0.9);
      const by = (f.turn * past) / 1000 - (step / page.height) * 0.34 * near;
      spin += by;
      // The lamp swings slowly around the record, rising where it turns back, so it is never
      // quite still. It leans with the pointer.
      const sway = Math.sin(time * 0.3) * 0.17 * Math.min(1, near * 2.4);
      const [lx, ly] = [f.lampX, f.lampY];
      f.lampX = lx * Math.cos(sway) - ly * Math.sin(sway) + lean.x * 0.28 * near;
      f.lampY = lx * Math.sin(sway) + ly * Math.cos(sway);
      f.lampZ *= 1 + Math.cos(time * 0.3) * 0.16 * Math.min(1, near * 2.4);
      let shown = spin;
      if (page.label.printed && stops.some((stop) => stop.label) && s > stops.find((stop) => stop.label).at - page.height) {
        printSpin = printSpin === null ? 0.5 : printSpin + by;
        shown = printSpin;
      } else printSpin = null;
      draw(gl, at, f, { spin: shown, grain: (Math.floor(time * 24) * 17.3) % 911, top: page.scroll, span: page.height });
      catchLight(f);
      if (busy) wake();
      else timer = setTimeout(wake, near < 0.33 || Math.abs(lean.to - lean.x) > 0.03 ? REST.near : REST.far);
    };

    layout();
    document.documentElement.classList.add("has-record");
    let pending = 0;
    const relayout = () => {
      pending ||= setTimeout(() => {
        pending = 0;
        layout();
        wake();
      }, 90);
    };
    const watcher = new ResizeObserver(relayout);
    watcher.observe(canvas);
    watcher.observe(document.body);
    addEventListener("scroll", wake, { passive: true });
    document.addEventListener("visibilitychange", wake);
    if (matchMedia("(hover: hover)").matches)
      addEventListener("pointermove", (e) => (lean.to = (e.clientX / innerWidth) * 2 - 1), { passive: true });
    canvas.addEventListener("webglcontextlost", () => document.documentElement.classList.remove("has-record"));
    wake();
  };

  // ---- Held still ----
  // One still for each stretch of the page, fading into the next, all of them lying on
  // the page itself: nothing moves unless the page does.
  const stills = (canvas, gl, at) => {
    const probe = room.querySelector("canvas");
    const paint = () => {
      measure(probe);
      mapWords(gl);
      room.classList.add("is-still");
      room.style.height = `${page.length}px`;
      room.querySelectorAll(".still").forEach((node) => node.remove());
      const aspect = page.width / page.height;
      const scale = Math.min(1, devicePixelRatio || 1);
      const middles = stops.map((stop) => stop.at + page.height / 2);
      const cuts = [0, ...middles.slice(1).map((m, i) => (m + middles[i]) / 2), page.length];
      // The opening has the whole first screen to itself.
      cuts[1] = Math.max(cuts[1], page.height * 1.12);
      stops.forEach((stop, i) => {
        const fade = Math.min(220, (cuts[i + 1] - cuts[i]) / 2.2);
        const top = Math.max(0, cuts[i] - (i ? fade : 0));
        const bottom = Math.min(page.length, cuts[i + 1] + fade);
        const span = bottom - top;
        if (span < 2) return;
        page.scroll = stop.at;
        const f = { ...frameAt(stop.at, opening(aspect, TAKE)) };
        if (i && !stop.label) f.printed = f.keyhole = 0;
        // The same picture on a sheet of another height.
        const zoom = page.height / span;
        f.lens -= Math.log(zoom);
        f.cx *= zoom;
        f.cy = f.cy * zoom + (top + span / 2 - middles[i]) / span;
        canvas.width = Math.round(page.width * scale);
        canvas.height = Math.round(span * scale);
        gl.viewport(0, 0, canvas.width, canvas.height);
        draw(gl, at, f, { spin: stop.label ? 0.3 : -0.1, grain: 7, top, span });
        const sheet = document.createElement("canvas");
        sheet.className = "still";
        sheet.width = canvas.width;
        sheet.height = canvas.height;
        sheet.style.cssText = `top:${top}px;height:${span}px;--in:${i ? fade * 2 : 0}px`;
        sheet.getContext("2d").drawImage(canvas, 0, 0);
        room.append(sheet);
      });
      document.documentElement.classList.add("has-record");
    };
    paint();
    let pending = 0;
    let size = "";
    new ResizeObserver(() => {
      const now = `${innerWidth} ${document.body.scrollHeight}`;
      if (now === size) return;
      size = now;
      clearTimeout(pending);
      pending = setTimeout(paint, 160);
    }).observe(document.body);
  };

  if (photo && room) photo.decode().then(start, () => {});
}
