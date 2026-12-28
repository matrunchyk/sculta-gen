import fs from "node:fs";
import assert from "node:assert/strict";
import * as T from "three";
import { GLTFLoader } from "three/examples/jsm/loaders/GLTFLoader.js";
const page = fs.readFileSync("sculta_gen/assets/dashboard.html", "utf8");
assert.doesNotMatch(page, /\stitle\s*=\s*["']|(?<!document)\.title\s*=(?!=)/i);
assert.match(page, /setAttribute\("role", "tooltip"\)/);
let code = page.slice(page.indexOf("  function axisVec("), page.indexOf("  function render3D("));
let raf = [],
  controls = [],
  studio = { T, btnCtl: { classList: { add() {} } } };
function make(tag, cls, label) {
  const el = {
    tag,
    cls,
    label,
    style: {setProperty(k,v){this[k]=v;}},
    classList: {
      toggle(key, on) {
        this[key] = on;
      },
      add() {},
      contains(key) {
        return this[key] || false;
      },
    },
    dataset: {},
    children: [],
    appendChild(x) {
      this.children.push(x);
    },
    replaceChildren() {
      this.children = [];
    },
    setAttribute(k, v) {
      this[k] = v;
    },
    addEventListener(e, fn) {
      this[e] = fn;
    },
  };
  controls.push(el);
  return el;
}
const panel = make("panel");
let api = new Function(
  "studio",
  "el",
  "$",
  "resizeStudio",
  "requestAnimationFrame",
  "document",
  "SWATCHES",
  code + ";return {collectRig,buildRigPanel,applyMotion,applyLight,resetRig,tickRig}",
)(
  studio,
  make,
  () => panel,
  () => {},
  (cb) => raf.push(cb),
  { createElement: make },
  [["test", "#000000"]],
);
// Include endpoints that do not happen to occur in an archive.
for (let [min, max, value] of [
  [-1.2, 0, -0.2],
  [-2, -1, -1.3],
  [1, 2, 1.3],
  [-1, 2, 0.1],
]) {
  let obj = new T.Group();
  obj.position.set(1, 2, 3);
  obj.userData.game = { target: "leaf", motion: { type: "slide", axis: "x", min, max, default: value } };
  let root = new T.Group();
  root.add(obj);
  studio.rig = api.collectRig(root, null);
  controls = [];
  api.buildRigPanel();
  let [row, slider, buttons] = controls.find((x) => x.dataset.node === "leaf").children;
  for (let i of [1, 0]) {
    buttons.children[i].click();
    raf.splice(0).forEach((f) => f(performance.now() + 1000));
    let expected = i ? max : min;
    assert.equal(obj.position.x, 1 + expected);
    assert(+slider.value === expected);
    assert.equal(row.children[1].textContent, expected + " m");
  }
  api.resetRig();
  assert.equal(obj.position.x, 1 + value);
}
// Starting all wheels mid-animation must preserve the attached slider and label.
{
  const root = new T.Group();
  for (const [target, type] of [
    ["door", "hinge"],
    ["wheel", "spin"],
    ["wheel2", "spin"],
  ]) {
    const node = new T.Group();
    node.userData.game = { target, motion: { type, axis: "x", min: -65, max: 0, default: 0 } };
    root.add(node);
  }
  studio.rig = api.collectRig(root, null);
  controls = [];
  api.buildRigPanel();
  const [row, input, buttons] = controls.find((x) => x.dataset.node === "door").children;
  assert(+input.min === 0);
  assert(+input.value === 0);
  assert.equal(input.style["--fill"], "0%");
  assert.equal(input.dataset.tip, "0°");
  buttons.children[1].click();
  const master = controls.find((x) => x.cls === "sw");
  master.click();
  raf.splice(0).forEach((f) => f(performance.now() + 1000));
  assert.equal(controls.filter((x) => x.dataset.node === "door").length, 1);
  assert.equal(+input.value, 65);
  assert.equal(input.style["--fill"], "100%");
  assert.equal(input.dataset.tip, "-65°");
  assert.equal(input["aria-valuetext"], "-65°");
  assert.equal(row.children[1].textContent, "-65°");
  assert(studio.spinMaster);
  studio.rig.motions[1].toggle.click();
  assert(!studio.spinMaster && studio.rig.motions[2].playing);
  api.resetRig();
}
{
  const root = new T.Group(),
    obj = new T.Group();
  root.add(obj);
  obj.rotation.z = Math.PI / 2;
  obj.userData.game = { target: "oblique", motion: { type: "slide", axis: [1, 1, 0], min: -1, max: 1 } };
  const m = api.collectRig(root, null).motions[0];
  api.applyMotion(m, 1);
  assert(obj.position.distanceTo(new T.Vector3(-Math.SQRT1_2, Math.SQRT1_2, 0)) < 1e-8);
}
// Two leaves with duplicate names, linked handles, two lamp pairs sharing a
// switch, repeated flashing beacons, two paints and a fixed strip of trim.
{
  const root = new T.Group(),
    neutral = new T.MeshStandardMaterial({ color: 0x334455 });
  const piece = (parent, name, material = neutral) => {
    const mesh = new T.Mesh(new T.BoxGeometry(1, 1, 1), material);
    mesh.name = name;
    parent.add(mesh);
    return mesh;
  };
  const trim = piece(root, "trim");
  const leaves = [];
  for (const [side, sign] of [
    ["left", -1],
    ["right", 1],
  ]) {
    const hinge = new T.Group();
    root.add(hinge);
    hinge.position.x = sign;
    hinge.name = "door";
    hinge.userData.game = {
      target: side + "/door",
      motion: { type: "hinge", axis: "y", min: Math.min(0, sign * 90), max: Math.max(0, sign * 90) },
    };
    const panel = piece(hinge, "panel");
    panel.position.x = -sign / 2;
    panel.userData = { game: { target: side + "/panel" }, tags: ["paintable"] };
    const handle = piece(hinge, "handle");
    handle.position.x = -sign;
    leaves.push({ hinge, handle, panel });
    for (const role of ["front", "back", "beacon"]) {
      const lamp = piece(root, role);
      lamp.userData.game = {
        target: side + "/" + role,
        light: {
          role,
          group: role,
          mode: role === "beacon" ? "blink" : "toggle",
          color: "#ff7700",
          intensity: 3,
        },
      };
    }
  }
  const r = (studio.rig = api.collectRig(root, null));
  assert.deepEqual([r.motions.length, r.lights.length, r.paints.length], [2, 3, 2]);
  for (const [i, m] of r.motions.entries()) {
    const angle = i === 0 ? -90 : 90;
    for (const v of [0, angle / 2, angle, 0]) {
      api.applyMotion(m, v);
      const current = leaves[i].handle.getWorldPosition(new T.Vector3());
      const base = leaves[i].hinge.position;
      assert(Math.abs(current.distanceTo(base) - 1) < 1e-8);
      assert(Math.abs(current.z - Math.sin((v * Math.PI) / 180) * base.x) < 1e-8);
    }
  }
  for (const L of r.lights) {
    assert.equal(L.mats.length, 2);
    for (const x of L.mats) assert.equal(x.mat.emissive.getHexString(), "ff7700");
    L.on = false;
    api.applyLight(L);
    for (const other of r.lights)
      for (const x of other.mats) assert.equal(x.mat.emissiveIntensity, other === L ? 0 : 3);
    L.on = true;
    api.applyLight(L);
  }
  api.tickRig(r, 0, 0.625);
  assert(r.lights.find((x) => x.group === "beacon").mats.every((x) => x.mat.emissiveIntensity < 0.5));
  r.paints[0].mats[0].mat.color.set("#ffffff");
  assert(r.paints[1].mats[0].mat.color.equals(trim.material.color));
  assert.equal(trim.material.color.getHexString(), "334455");
  api.resetRig();
  assert(r.paints.every((p) => p.mats[0].mat.color.equals(trim.material.color)));
}
// A single beacon may declare role and blink without a shared group. Isolation,
// blink, recolor and Reset All still have to restore the original state.
{
  const root = new T.Group();
  const lamp = new T.Mesh(new T.BoxGeometry(1, 1, 1), new T.MeshStandardMaterial({ color: 0x222222 }));
  lamp.material.name = "beacon_amber";
  lamp.userData.game = {
    target: "beacon_amber",
    light: { role: "beacon", mode: "blink", color: "#ff9500", intensity: 4 },
  };
  const body = new T.Mesh(new T.BoxGeometry(1, 1, 1), new T.MeshStandardMaterial({ color: 0xaa0000 }));
  body.material.name = "paint_primary";
  body.userData.tags = ["paintable"];
  body.userData.game = { target: "paint_primary", tags: ["paintable"] };
  root.add(lamp, body);
  const r = (studio.rig = api.collectRig(root, {
    materials: {
      beacon_amber: { light: { role: "beacon", mode: "blink", color: "#ff9500", intensity: 4 } },
      paint_primary: { tags: ["paintable"] },
    },
  }));
  assert.equal(r.lights.length, 1);
  assert.equal(r.lights[0].role, "beacon");
  r.lights[0].on = false;
  api.applyLight(r.lights[0]);
  assert.equal(lamp.material.emissiveIntensity, 0);
  r.paints[0].mats[0].mat.color.set("#019ade");
  assert.equal(body.material.color.getHexString(), "019ade");
  api.resetRig();
  assert.equal(r.lights[0].on, true);
  assert.equal(lamp.material.emissiveIntensity, 4);
  assert.equal(body.material.color.getHexString(), "aa0000");
}
// Steering composes yaw with existing roll and rotates an off-origin rim in place.
// GLB rotations are stored as float32. angleTo assumes unit quaternions.
function angle(a,b) { return a.clone().normalize().angleTo(b.clone().normalize()); }
function exerciseSteering(r, m) {
  const fronts = m.links.filter(n => n.yawAxis);
  assert.equal(fronts.length, 2);
  const input = m.nodes[0];
  const anchor = new T.Vector3(...m.spec.pivot);
  const rest = anchor.clone().applyQuaternion(input.q0).add(input.p0);
  const spin = r.motions.filter(x => fronts.includes(x.nodes[0]));
  const other = r.motions.filter(x => x.type === "spin" && !spin.includes(x));
  const steady = other.map(x => x.nodes[0].obj.quaternion.clone());
  spin.forEach(x => x.playing = true);
  let elapsed = 0;
  for (const v of [m.min, m.min / 2, 0, m.max, 0]) {
    api.applyMotion(m, v);
    api.tickRig(r, 0.125, 0);
    elapsed += 0.125;
    const pos = anchor.clone().applyQuaternion(input.obj.quaternion).add(input.obj.position);
    assert(pos.distanceTo(rest) < 1e-6);
    for (const wheel of spin) {
      const n = wheel.nodes[0];
      const yaw = -25 * Math.PI / 180 * v / (v < 0 ? -m.min : m.max);
      const q = new T.Quaternion().setFromAxisAngle(new T.Vector3(0,1,0),yaw)
        .multiply(n.q0).multiply(new T.Quaternion().setFromAxisAngle(n.axis,elapsed*wheel.speed*2*Math.PI));
      assert(angle(n.obj.quaternion,q) < 1e-5);
      assert(n.obj.position.distanceTo(n.p0)<1e-8);
      // A point on the axle should pivot around the hub without orbiting it.
      const probe = n.axis.clone().applyQuaternion(n.q0).applyAxisAngle(new T.Vector3(0,1,0),yaw);
      assert(n.axis.clone().applyQuaternion(n.obj.quaternion).distanceTo(probe)<1e-5);
      for (const follower of n.followers) {
        assert(angle(follower.obj.quaternion,n.obj.quaternion)<1e-6);
        assert(follower.obj.position.distanceTo(n.p0)<1e-6);
      }
    }
    other.forEach((x,i) => assert(angle(x.nodes[0].obj.quaternion,steady[i])<1e-6));
  }
  api.resetRig();
  for (const n of [...fronts,input]) {
    assert(angle(n.obj.quaternion,n.q0)<1e-6);
    assert(n.obj.position.distanceTo(n.p0)<1e-6);
  }
}
{
  const car = new T.Group();
  for (const target of ["left","right","rear","rim"]) {
    const node = new T.Group();
    node.userData.game = {target, motion: target === "rim" ? {
      type:"hinge",axis:[0,.6,-.8],pivot:[.4,1,.3],min:-180,max:180,default:0,
      steering:{limit:25, links:["left","right"].map(target=>({target,role:"front",axis:[0,-1,0]}))}
    } : {type:"spin",axis:"x"}};
    car.add(node);
  }
  const r = studio.rig = api.collectRig(car,null);
  exerciseSteering(r,r.motions.find(m=>m.links));
}
let stats = { steering:0, beacons:0, casters:0, jobs: 0, motions: 0, slides: 0, lights: 0, paints: 0, tires: 0, maxDrift: 0 };
for (let dir of process.argv[2] ? fs.readdirSync(process.argv[2]) : []) {
  let path = process.argv[2] + "/" + dir + "/";
  if (!fs.existsSync(path + "rig.json")) continue;
  let rig = JSON.parse(fs.readFileSync(path + "rig.json")),
    b = fs.readFileSync(path + "model.glb");
  for (let input of [rig, null]) {
    let { scene } = await new GLTFLoader().parseAsync(
      b.buffer.slice(b.byteOffset, b.byteOffset + b.byteLength),
      "",
    );
    let r = (studio.rig = api.collectRig(scene, input));
    let expect = Object.values(rig.nodes).filter((v) => v.motion).length;
    assert.equal(r.motions.length, expect, dir);
    for (const m of r.motions.filter(m=>m.spec.steering)) {
      exerciseSteering(r,m);
      if (!input) stats.steering++;
    }
    if (input) continue;
    for (const swivel of r.motions.filter(x=>x.type==="spin" && /caster/i.test(x.name) && x.nodes[0].axis.y===1)) {
      const pin=swivel.nodes[0].obj;
      const roll=r.motions.find(x=>x.type==="spin" && x.nodes[0].obj.parent===pin);
      if (!roll) continue;
      const axle=roll.nodes[0];
      const offset=axle.obj.position.clone();
      offset.y=0;
      if (offset.length()<1e-6) continue;
      assert(Math.abs(offset.normalize().dot(axle.axis.clone().applyQuaternion(axle.q0)))<1e-4);
      const pivot=pin.getWorldPosition(new T.Vector3());
      const radius=axle.obj.getWorldPosition(new T.Vector3()).distanceTo(pivot);
      swivel.playing=roll.playing=true;
      for(let i=0;i<8;i++){
        api.tickRig(r,0.125,0);
        assert(pin.getWorldPosition(new T.Vector3()).distanceTo(pivot)<1e-6);
        assert(Math.abs(axle.obj.getWorldPosition(new T.Vector3()).distanceTo(pivot)-radius)<1e-6);
      }
      stats.casters++;
      api.resetRig();
    }
    stats.jobs++;
    stats.motions += expect;
    stats.lights += r.lights.length;
    stats.paints += r.paints.length;
    controls = [];
    api.buildRigPanel();
    let items = controls.filter((x) => x.dataset.node);
    for (let m of r.motions) {
      let n = m.nodes[0],
        o = n.obj;
      if (m.type === "spin") {
        if ((process.env.HUB_CASES || "").split(",").includes(dir) && /^wheel_[fr][lr]$/.test(m.name)) {
          let tire = o.children.find((x) => /tire/i.test(x.name));
          assert(tire);
          const center = () => new T.Box3().setFromObject(tire, true).getCenter(new T.Vector3());
          scene.updateMatrixWorld(true);
          let before = center();
          m.playing = true;
          api.tickRig(r, 0.5 / Math.abs(m.speed), 0);
          m.playing = false;
          scene.updateMatrixWorld(true);
          let drift = center().distanceTo(before);
          stats.maxDrift = Math.max(stats.maxDrift, drift);
          stats.tires++;
          assert(drift < 1e-4, dir + " " + drift);
          o.quaternion.copy(n.q0);
        }
        continue;
      }
      let item = items.find((x) => x.dataset.node === m.name),
        [row, slider, buttons] = item.children;
      const oneWay = m.type === "hinge" && (m.min === 0 || m.max === 0);
      if (oneWay) {
        assert(+slider.min === 0 && +slider.value === Math.abs(m.value));
        slider.value = slider.max / 2;
        slider.input();
        assert.equal(m.value, (m.min + m.max) / 2);
        assert.equal(slider["aria-valuetext"], row.children[1].textContent);
      }
      if (m.spec.steering) {
        for (const [i, v] of [[0,m.min],[2,m.max],[1,0]]) {
          buttons.children[i].click();
          raf.splice(0).forEach(fn=>fn(performance.now()+1000));
          assert.equal(m.value,v);
        }
        continue;
      }
      let actual = buttons.children;
      if (m.type === "slide") stats.slides++;
      let endpoints =
        m.type === "slide"
          ? [m.min, m.max]
          : [m.min <= 0 && m.max >= 0 ? 0 : m.min, Math.abs(m.min) > Math.abs(m.max) ? m.min : m.max];
      for (let i of [1, 0, 1]) {
        actual[i].click();
        raf.splice(0).forEach((fn) => fn(performance.now() + 1000));
        let v = endpoints[i];
        if (oneWay) {
          assert(+slider.value === (i ? +slider.max : 0));
          assert.equal(slider.style["--fill"], i ? "100%" : "0%");
          assert.equal(slider.dataset.tip, slider["aria-valuetext"]);
          assert(m.value === v);
          assert.equal(slider["aria-valuetext"], Math.round(v * 100) / 100 + "°");
        }
        if (m.type === "slide") {
          assert(+slider.value === v);
          assert.equal(row.children[1].textContent, Math.round(v * 100) / 100 + " m");
          assert(
            o.position.distanceTo(n.p0.clone().addScaledVector(n.axis.clone().applyQuaternion(n.q0), v)) <
              1e-7,
          );
        } else {
          let q = n.q0
            .clone()
            .multiply(new T.Quaternion().setFromAxisAngle(n.axis, (m.value * Math.PI) / 180));
          assert(o.quaternion.angleTo(q) < 1e-6);
        }
      }
      actual[0].click();
      actual[1].click();
      api.resetRig();
      raf.splice(0).forEach((fn) => fn(performance.now() + 1e3));
      assert(m.value === m.spec.default);
    }
    for (let L of r.lights) {
      const row = controls.find(x=>x.dataset.light===L.name);
      const blink = row?.children.find(x=>x.tag==="button" && x.label==="Blink");
      if (blink) {
        stats.beacons++;
        const mode=L.mats[0].mode;
        blink.click();
        assert(L.mats.every(x=>x.mode!==mode));
        blink.click();
        assert(L.mats.every(x=>x.mode===mode));
      }
      L.on = false;
      api.applyLight(L);
      api.tickRig(r, 0.1, 1);
      assert(L.mats.every((x) => x.mat.emissiveIntensity === 0));
      L.on = true;
      api.applyLight(L);
      assert(L.mats.every((x) => x.mat.emissiveIntensity === x.base && x.mat.emissive.equals(x.e0)));
      api.tickRig(r, 0, 0.625);
      for (const x of L.mats)
        assert(Math.abs(x.mat.emissiveIntensity - x.base * (x.mode === "blink" ? 0.15 : 1)) < 1e-6);
      api.applyLight(L);
    }
    for (let p of r.paints) {
      controls = [];
      api.buildRigPanel();
      let picker = controls.find((x) => x.dataset.paint === p.name).children[0].children[1];
      picker.value = "#019ade";
      picker.input();
      assert(p.mats.every((x) => x.mat.color.getHexString() === "019ade"));
      for (let other of r.paints.filter((q) => q !== p))
        assert(other.mats.every((x) => x.mat.color.equals(x.c0)));
      api.resetRig();
      assert(p.mats.every((x) => x.mat.color.equals(x.c0)));
    }
  }
}
if (process.argv[2]) {
  assert(stats.jobs > 0);
  console.log(stats);
} else console.log("Dashboard playback fixtures passed");
