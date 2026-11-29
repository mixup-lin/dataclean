/**
 * DataClean 前端离线构建脚本
 *
 * 作用：把 Vue 3（含运行时模板编译器）与 Naive UI 打包为单个 IIFE，
 * 产物写入 ../static/vendor/naive-vue.js，浏览器直接 <script src> 加载。
 *
 * 同时生成 webui/build-manifest.json（源码 + 产物 sha256），用于发现
 * 改了源码却漏 build、或产物被手改的情况：
 *   node webui/build.mjs           # 构建并刷新 manifest
 *   node webui/build.mjs --check   # 只校验 hash，不构建（退出码 0/1）
 *
 * 关键约束：
 * - 运行时完全离线：所有依赖打进 bundle，不引用任何 CDN；
 * - Naive UI 采用 CSS-in-JS，样式由 JS 运行时注入 <style>，无需单独 CSS 文件；
 * - 只在开发/维护阶段需要 Node + npm，最终用户运行 Web 服务无需 Node。
 */
import { build } from "esbuild";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import path from "node:path";
import fs from "node:fs";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..");
const outfile = path.resolve(root, "static/vendor/naive-vue.js");
const manifestPath = path.resolve(here, "build-manifest.json");

const HASH_ALGO = "sha256";
const SOURCE_FILES = ["webui/entry.js", "webui/package.json", "webui/package-lock.json"];
const OUTPUT_FILES = ["static/vendor/naive-vue.js"];

function hashFile(rel) {
  const abs = path.resolve(root, rel);
  if (!fs.existsSync(abs)) { return null; }
  return createHash(HASH_ALGO).update(fs.readFileSync(abs)).digest("hex");
}

function collect(rels) {
  const out = {};
  for (const rel of rels) {
    const hash = hashFile(rel);
    if (hash !== null) { out[rel] = hash; }
  }
  return out;
}

function checkManifest() {
  if (!fs.existsSync(manifestPath)) {
    console.error(`[FAIL] 缺少 manifest：${manifestPath}（请先运行 node webui/build.mjs）`);
    return false;
  }
  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  if (manifest.version !== 1 || manifest.algorithm !== HASH_ALGO) {
    console.error("[FAIL] manifest 版本 / 哈希算法不匹配");
    return false;
  }
  let ok = true;
  for (const group of ["sources", "outputs"]) {
    const recorded = manifest[group] || {};
    const current = collect(group === "sources" ? SOURCE_FILES : OUTPUT_FILES);
    const names = new Set([...Object.keys(recorded), ...Object.keys(current)]);
    for (const rel of names) {
      const was = recorded[rel] || "(缺失)";
      const now = current[rel] || "(缺失)";
      if (was !== now) {
        ok = false;
        console.error(`[FAIL] ${group} ${rel}: manifest=${was} 当前=${now}`);
      }
    }
  }
  console.log(ok
    ? "[OK] 源码与构建产物 hash 一致（未发现漏 build / 产物被改动）"
    : "[FAIL] 源码或产物与 manifest 不一致，请重新构建并确认改动来源");
  return ok;
}

if (process.argv.includes("--check")) {
  process.exit(checkManifest() ? 0 : 1);
}

fs.mkdirSync(path.dirname(outfile), { recursive: true });

const result = await build({
  entryPoints: [path.resolve(here, "entry.js")],
  bundle: true,
  write: false,
  format: "iife",
  globalName: "DataCleanUI",
  // 统一到带运行时编译器的 Vue 构建：页面可用 template 字符串编写，
  // Naive UI 内部对 vue 的引用也会走同一份实例，避免双实例问题。
  alias: { vue: "vue/dist/vue.esm-bundler.js" },
  target: ["es2020"],
  minify: true,
  legalComments: "none",
  define: {
    "process.env.NODE_ENV": '"production"',
    __VUE_OPTIONS_API__: "true",
    __VUE_PROD_DEVTOOLS__: "false",
    __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: "false",
  },
  logLevel: "info",
});

const bytes = result.outputFiles[0].contents;
fs.writeFileSync(outfile, bytes);
const manifest = {
  version: 1,
  algorithm: HASH_ALGO,
  sources: collect(SOURCE_FILES),
  outputs: collect(OUTPUT_FILES),
};
fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + "\n", "utf8");
console.log(`built ${outfile} (${(bytes.length / 1024).toFixed(1)} KiB)`);
console.log(`manifest ${manifestPath}`);
