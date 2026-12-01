/**
 * 验证 Vue 交互：点击按钮后生成的原生 POST form 是否含正确 action / 字段名。
 */
import { JSDOM, VirtualConsole } from "jsdom";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..");
const bundle = readFileSync(path.join(root, "static/vendor/naive-vue.js"), "utf8");
const app = readFileSync(path.join(root, "static/vendor/app.js"), "utf8");
const pages = JSON.parse(execFileSync("python", [path.join(here, "dump-pages.py")], {
  encoding: "utf8", cwd: root, maxBuffer: 20 * 1024 * 1024,
  env: { ...process.env, PYTHONIOENCODING: "utf-8" },
}));

const vc = new VirtualConsole();
const errors = [];
vc.on("jsdomError", (e) => errors.push(e.message));
vc.on("warn", (...a) => errors.push(a.join(" ")));
const dom = new JSDOM(pages["/"], {
  runScripts: "outside-only", pretendToBeVisual: true,
  url: "http://127.0.0.1/", virtualConsole: vc,
});
const { window } = dom;

// SSR 表单是字段契约的唯一事实源：挂载前先记录每个 action 应提交的字段集合。
function submittedNames(form) {
  const names = new Set();
  Array.from(form.elements).forEach((el) => {
    if (!el.name || el.disabled) { return; }
    const type = (el.type || "").toLowerCase();
    if (type === "button" || type === "submit" || type === "reset") { return; }
    if ((type === "checkbox" || type === "radio") && !el.checked) { return; }
    names.add(el.name);
  });
  return Array.from(names).sort();
}
const expectedFields = {};
const sourceActionMap = { "/run": "/plan", "/rules/save": "/execute" };
Array.from(window.document.querySelectorAll("form[action]")).forEach((f) => {
  const baseAction = f.getAttribute("action");
  if (!baseAction || f.getAttribute("method")?.toLowerCase() !== "post") { return; }
  expectedFields[baseAction] = submittedNames(f);
  // formaction 按钮复用所在表单的全部字段。
  Object.keys(sourceActionMap).forEach((derived) => {
    if (sourceActionMap[derived] === baseAction) {
      expectedFields[derived] = submittedNames(f);
    }
  });
});

// 拦截 form.submit，记录提交内容而不真正导航
const submits = [];
window.HTMLFormElement.prototype.submit = function () {
  const fields = {};
  Array.from(this.elements).forEach((el) => {
    if (el.name) { fields[el.name] = el.value; }
  });
  submits.push({
    action: this.action, method: this.method, fields,
    names: submittedNames(this),
  });
};
window.eval(bundle);
window.eval(app);
window.document.dispatchEvent(new window.Event("DOMContentLoaded", { bubbles: true }));
await new Promise((r) => setTimeout(r, 250));

const doc = window.document;
const buttons = Array.from(doc.querySelectorAll("#dc-vue-root button"));
console.log("buttons:", buttons.map((b) => b.textContent.trim()).filter(Boolean));
// 意图字段名：按 name 定位，不依赖 DOM 顺序
const intentTa = doc.querySelector('#dc-vue-root [name="intent"], #dc-vue-root textarea');
if (intentTa) {
  intentTa.value = "测试需求";
  intentTa.dispatchEvent(new window.Event("input", { bubbles: true }));
}
function clickByText(txt) {
  const b = buttons.find((x) => x.textContent.trim().indexOf(txt) >= 0);
  if (b) { b.dispatchEvent(new window.MouseEvent("click", { bubbles: true })); return true; }
  return false;
}

let pass = 0, total = 0;
function check(label, cond) {
  total++; if (cond) { pass++; console.log("  OK", label); } else { console.log("  FAIL", label); }
}
// Vue 层有意补充的字段（不改变后端契约，仅显式声明生成路径 / 需求来源）。
const allowedExtras = {
  "/plan": ["generation_path"],
  "/run": ["generation_path"],
  "/rules/save": ["intent"],
  "/extract": ["eco"], // 节能开关未勾选时 Vue 仍显式提交空值
};
function checkFields(label, submit) {
  const action = submit && submit.action ? new URL(submit.action, "http://127.0.0.1").pathname : "";
  const expected = expectedFields[action] || [];
  const allowed = allowedExtras[action] || [];
  const actual = submit ? submit.names : [];
  const actualSet = new Set(actual);
  const missing = expected.filter((n) => !actualSet.has(n));
  const added = actual.filter((n) => !expected.includes(n));
  const disallowed = added.filter((n) => !allowed.includes(n));
  const same = expected.length > 0 && missing.length === 0 && disallowed.length === 0;
  check(label + " (SSR 字段全集)", same);
  if (!same) {
    console.log("    expected:", expected.join(","));
    console.log("    actual  :", actual.join(","));
    console.log("    missing :", missing.join(","), "disallowed:", disallowed.join(","));
  }
}

function findSubmit(action) {
  return submits.find((s) => s.action.endsWith(action));
}

clickByText("生成规则 JSON");
const planSubmit = findSubmit("/plan");
check("plan action", !!planSubmit);
check("plan intent", !!planSubmit && "intent" in planSubmit.fields);
check("plan method post", !!planSubmit && planSubmit.method === "post");
checkFields("plan", planSubmit);

clickByText("生成并立即执行");
const runSubmit = findSubmit("/run");
check("run action", !!runSubmit);
checkFields("run", runSubmit);

clickByText("校验并执行规则");
const executeSubmit = findSubmit("/execute");
check("execute action + rule_json", !!executeSubmit &&
  "rule_json" in executeSubmit.fields);
checkFields("execute", executeSubmit);

clickByText("保存到规则库");
const saveSubmit = findSubmit("/rules/save");
check("save action + fields", !!saveSubmit &&
  "rule_name" in saveSubmit.fields && "rule_json" in saveSubmit.fields);
checkFields("save", saveSubmit);

// ---------------- 抽取页：上传字段与异步模式回填 ----------------
const extractDom = new JSDOM(pages["/extract"], {
  runScripts: "outside-only", pretendToBeVisual: true,
  url: "http://127.0.0.1/", virtualConsole: vc,
});
const ew = extractDom.window;
const extractForm = ew.document.querySelector('form[action="/extract"]');
if (extractForm) { expectedFields["/extract"] = submittedNames(extractForm); }
const ssrExtractReady = !!extractForm &&
  !!extractForm.querySelector('input[type="file"][name="doc_files"][multiple]') &&
  !!extractForm.querySelector('input[name="csrf_token"]');
// 模拟服务端回填「异步」，验证 Vue 状态读取的是 checked 的 radio。
Array.from(ew.document.querySelectorAll('[name="mode"]')).forEach((r) => {
  r.checked = r.value === "async";
});
const extractSubmits = [];
ew.fetch = async (url, options) => {
  extractSubmits.push({ action: url, options });
  return { text: async () => "<!doctype html><html><body>ok</body></html>" };
};
ew.eval(bundle);
ew.eval(app);
ew.document.dispatchEvent(new ew.Event("DOMContentLoaded", { bubbles: true }));
await new Promise((r) => setTimeout(r, 250));
const fileInput = ew.document.querySelector('#dc-vue-root input[type="file"][name="doc_files"]');
check("Vue doc_files 上传控件", !!fileInput && fileInput.multiple);
if (fileInput) {
  Object.defineProperty(fileInput, "files", { configurable: true, value: [
    new ew.File(["合同甲"], "a.txt", { type: "text/plain" }),
    new ew.File(["合同乙"], "b.txt", { type: "text/plain" }),
  ] });
  fileInput.dispatchEvent(new ew.Event("change", { bubbles: true }));
}
await new Promise((r) => setTimeout(r, 50));
const ecoInput = Array.from(ew.document.querySelectorAll('#dc-vue-root [role="checkbox"], #dc-vue-root input[type="checkbox"]'))
  .find((input) => (input.closest("label") || input.parentElement)?.textContent.includes("节能模式"));
if (ecoInput) { ecoInput.click(); }
await new Promise((r) => setTimeout(r, 50));
const extractBtn = Array.from(ew.document.querySelectorAll("#dc-vue-root button"))
  .find((b) => b.textContent.indexOf("执行结构化抽取") >= 0);
if (extractBtn) {
  extractBtn.dispatchEvent(new ew.MouseEvent("click", { bubbles: true }));
}
await new Promise((r) => setTimeout(r, 50));
const extractSubmit = extractSubmits[0];
const fd = extractSubmit && extractSubmit.options.body;
check("extract FormData 请求", !!fd && typeof fd.getAll === "function");
check("extract action", !!extractSubmit && extractSubmit.action.endsWith("/extract"));
check("extract 不手动设置 Content-Type", !!extractSubmit &&
  !extractSubmit.options.headers?.["Content-Type"]);
check("extract 两个真实文件 part", !!fd && fd.getAll("doc_files").length === 2 &&
  fd.get("doc_files") instanceof ew.File);
check("extract eco=1", !!fd && fd.get("eco") === "1");
check("extract async 模式回填", !!fd && fd.get("mode") === "async");
check("extract SSR 字段全集", !!fd && expectedFields["/extract"].every((n) => fd.has(n)));
check("SSR 无 JS 上传与 CSRF 字段", ssrExtractReady);
if (!ssrExtractReady) { console.log("SSR 诊断", !!extractForm?.querySelector('input[type="file"][name="doc_files"][multiple]'), !!extractForm?.querySelector('input[name="csrf_token"]')); }

console.log(`\n${pass}/${total} checks passed; jsdom errors=${errors.length}`);
if (errors.length) { errors.slice(0, 3).forEach((e) => console.log("  ERR", e.slice(0, 200))); }
process.exit(pass === total && errors.length === 0 ? 0 : 1);
