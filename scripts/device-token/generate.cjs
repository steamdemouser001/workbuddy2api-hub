#!/usr/bin/env node
'use strict';
// External X-Device-Token feeder for workbuddy2api-hub.
//
// Calls an official local TuringShield SDK to generate a real v3:... token,
// then atomically writes it to a file and/or pushes it to the gateway API
// (/settings/device-token or /settings/device-token/accounts/<uid>).
//
// Clients:
//   workbuddy (default): WorkBuddy desktop native/turing-sdk
//       configure/fetchDeviceToken; CN channel 109144, WorkBuddy / 5.13.2
//   cli: official CodeBuddy CLI 2.192.0 SDK
//       configure/fetchDeviceToken; CN channel 109137, native default product/version
//   vscode: official VSCode extension @tencent/turing-shield-sdk 1.6.3
//       initialize/fetchRiskDetect; CN channel 109137, CodeBuddy / 5.1.46889733
//
// This repository does NOT bundle, download, or fake the official SDK, Node, or Wine.
//
// Usage:
//   node scripts/device-token/generate.cjs --client <workbuddy|cli|vscode> --sdk <sdk-path> --out <file>
//   node scripts/device-token/generate.cjs --client <workbuddy|cli|vscode> --sdk <sdk-path> --push http://127.0.0.1:8788 --api-key <key> [--uid <uid>] [--ttl 600]
//   node scripts/device-token/generate.cjs --client <workbuddy|cli|vscode> --sdk <sdk-path> --out <file> --push <url> --api-key <key>
//
// SDK path:
//   WorkBuddy: installed native/turing-sdk directory (contains index.cjs)
//   CLI: official package root, vendor/turing/win32-x64, or turing_sdk.node
//   VSCode: extension's native/turing-shield directory, or raw @tencent+turing-shield-sdk.node
//
// Optional flags: --channel <id> --product <name> --version <ver> --tmf-url <url> --allow-mismatch --timeout-ms 15000
// Env fallbacks: WB_TURING_CLIENT, WB_TURING_SDK_DIR, WB_TURING_CHANNEL, WB_TURING_PRODUCT, WB_TURING_VERSION, WB_TURING_TMF_URL
//
// Security: only prints token length, never the token value itself.
const fs = require('node:fs');
const path = require('node:path');

const MAX_LEN = 131072;
const DOMESTIC_CHANNELS = new Set([109144, 109137]);
const OVERSEAS_CHANNELS = new Set([400111, 400101]);

const CLIENT_PRESETS = Object.freeze({
  workbuddy: {
    api: 'classic',
    channel: '109144',
    product: 'WorkBuddy',
    version: '5.13.2',
  },
  cli: {
    api: 'classic',
    channel: '109137',
    product: undefined,
    version: undefined,
  },
  vscode: {
    api: 'shield',
    channel: '109137',
    product: 'CodeBuddy',
    version: '5.1.46889733',
  },
});

function readSdkVariant(sdkPath) {
  const resolved = path.resolve(String(sdkPath));
  let baseDir = resolved;
  try {
    if (fs.existsSync(resolved) && fs.statSync(resolved).isFile()) {
      baseDir = path.dirname(resolved);
    }
  } catch {
    return '';
  }
  const candidates = [
    path.join(baseDir, 'build', 'Release', 'turing-sdk-variant.json'),
    path.join(baseDir, 'turing-sdk-variant.json'),
  ];
  for (const variantPath of candidates) {
    if (!fs.existsSync(variantPath)) continue;
    try {
      const raw = JSON.parse(fs.readFileSync(variantPath, 'utf8'));
      if (raw && typeof raw.variant === 'string') {
        return raw.variant.trim().toLowerCase();
      }
    } catch {
      return '';
    }
  }
  return '';
}

function validateSdkVariant(sdkPath, channel, allowMismatch = false) {
  const variant = readSdkVariant(sdkPath);
  const ch = Number(channel);
  if (!variant || allowMismatch || !Number.isFinite(ch)) {
    return { variant, ok: true };
  }
  if (variant === 'overseas' && DOMESTIC_CHANNELS.has(ch)) {
    throw new Error(
      `SDK variant mismatch: turing-sdk-variant.json is "overseas", refusing to use it with domestic channelId=${ch}. ` +
      'Use the CN domestic native/turing-sdk instead, or pass --allow-mismatch to override.'
    );
  }
  if (variant === 'domestic' && OVERSEAS_CHANNELS.has(ch)) {
    throw new Error(
      `SDK variant mismatch: turing-sdk-variant.json is "domestic", refusing to use it with overseas channelId=${ch}. ` +
      'Use the overseas native/turing-sdk instead, or pass --allow-mismatch to override.'
    );
  }
  return { variant, ok: true };
}

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith('--')) continue;
    const eq = a.indexOf('=');
    if (eq > 0) {
      out[a.slice(2, eq)] = a.slice(eq + 1);
    } else {
      const next = argv[i + 1];
      out[a.slice(2)] = next && !next.startsWith('--') ? (i++, next) : 'true';
    }
  }
  return out;
}

function isValidToken(tok) {
  if (typeof tok !== 'string') return false;
  const t = tok.trim();
  if (!t || t.length > MAX_LEN) return false;
  for (let i = 0; i < t.length; i++) {
    const code = t.charCodeAt(i);
    if (code < 0x21 || code > 0x7e) return false;
  }
  return true;
}

function sdkCandidates(sdkPath) {
  const resolved = path.resolve(String(sdkPath));
  let stat;
  try {
    stat = fs.statSync(resolved);
  } catch (_err) {
    throw new Error('SDK path not found: ' + resolved);
  }
  if (stat.isFile()) return [resolved];
  if (!stat.isDirectory()) throw new Error('SDK path is neither file nor directory: ' + resolved);
  const rels = [
    'index.cjs',
    'lib/index.js',
    'native/turing-shield/lib/index.js',
    'build/Release/turing_sdk.node',
    'turing_sdk.node',
    'vendor/turing/win32-x64/turing_sdk.node',
    'prebuilds/win32-x64/@tencent+turing-shield-sdk.node',
    'native/turing-shield/prebuilds/win32-x64/@tencent+turing-shield-sdk.node',
  ];
  const out = [];
  for (const rel of rels) {
    const full = path.join(resolved, rel);
    if (fs.existsSync(full) && fs.statSync(full).isFile()) out.push(full);
  }
  return out;
}

function loadSdkModule(sdkPath) {
  const candidates = sdkCandidates(sdkPath);
  if (!candidates.length) {
    throw new Error('No supported Turing SDK entry found under: ' + path.resolve(String(sdkPath)));
  }
  const errors = [];
  for (const candidate of candidates) {
    try {
      return { binding: require(candidate), entry: candidate };
    } catch (err) {
      errors.push(path.relative(path.resolve(String(sdkPath)), candidate) + ': ' +
                  (err && err.message ? err.message : String(err)));
    }
  }
  throw new Error('Failed to load Turing SDK: ' + errors.join(' | '));
}

function optionValue(argValue, envValue, presetValue, label) {
  const raw = argValue !== undefined ? argValue : envValue;
  if (raw === undefined || raw === '') return presetValue;
  if (raw === true) throw new Error('missing value for --' + label);
  return raw;
}

async function fetchToken({ sdkDir, client = 'workbuddy', channel, product, version, tmfUrl, allowMismatch = false, timeoutMs = 15000 }) {
  const preset = CLIENT_PRESETS[client];
  if (!preset) throw new Error('unknown --client: ' + client);
  const channelId = Number(channel);
  if (!Number.isInteger(channelId) || channelId <= 0) {
    throw new Error('invalid channel id: ' + channel);
  }
  validateSdkVariant(sdkDir, channelId, allowMismatch);
  const { binding, entry } = loadSdkModule(sdkDir);
  if (typeof binding.isSupported === 'function' && !binding.isSupported()) {
    const why = typeof binding.getLoadError === 'function' ? binding.getLoadError() : 'unsupported';
    throw new Error('SDK does not support this platform: ' + why);
  }

  let raw;
  if (preset.api === 'shield') {
    const fetchRisk = typeof binding.fetchRiskDetect === 'function'
      ? binding.fetchRiskDetect.bind(binding)
      : (typeof binding.syncFetchRiskDetect === 'function'
        ? binding.syncFetchRiskDetect.bind(binding)
        : null);
    if (typeof binding.initialize !== 'function' || !fetchRisk) {
      throw new Error('VSCode SDK missing initialize / fetchRiskDetect (' + entry + ')');
    }
    if (typeof product !== 'string' || !product || typeof version !== 'string' || !version) {
      throw new Error('VSCode client requires non-empty product and version');
    }
    await binding.initialize({
      channelId,
      productName: product,
      productVersion: version,
      enableKeyChainStorage: false,
    });
    const result = await fetchRisk(true, true);
    raw = typeof result === 'string' ? result : (result && result.token);
  } else {
    if (typeof binding.configure !== 'function' || typeof binding.fetchDeviceToken !== 'function') {
      throw new Error('SDK missing configure / fetchDeviceToken (' + entry + ')');
    }
    // CLI 2.192.0 deliberately passes undefined product/version so the native
    // SDK applies its own defaults, matching the official CLI bundle.
    // Pass 4th/5th args (disable keychain cache + tmfUrl) only when tmfUrl is set.
    if (tmfUrl) {
      binding.configure(channelId, product, version, false, tmfUrl);
    } else {
      binding.configure(channelId, product, version);
    }
    raw = await binding.fetchDeviceToken({
      usingCachedMessage: true,
      includesOutdatedMessage: false,
      includesDeviceInfo: true,
      timeoutMs,
    });
  }
  const tok = typeof raw === 'string' ? raw.trim() : '';
  if (!isValidToken(tok)) {
    throw new Error('SDK returned empty or invalid token (must be visible ASCII, <= 131072 bytes)');
  }
  return tok;
}

function writeAtomic(filePath, token) {
  const resolved = path.resolve(filePath);
  fs.mkdirSync(path.dirname(resolved), { recursive: true });
  const tmp = `${resolved}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, token + '\n', { mode: 0o600 });
  fs.renameSync(tmp, resolved);
}

async function pushToken({ baseUrl, apiKey, uid, token, ttl, timeoutMs }) {
  const cleanBase = String(baseUrl || '').replace(/\/+$/, '');
  const suffix = uid
    ? `/settings/device-token/accounts/${encodeURIComponent(String(uid).trim())}`
    : '/settings/device-token';
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let res;
  try {
    res = await fetch(cleanBase + suffix, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + String(apiKey || '').trim(),
      },
      body: JSON.stringify({ token, ttl_seconds: ttl }),
      signal: controller.signal,
    });
  } finally {
    clearTimeout(timer);
  }
  const text = await res.text();
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}: ${text.slice(0, 200)}`);
  }
  return text;
}

function usageText() {
  const lines = fs.readFileSync(__filename, 'utf8').split('\n');
  const header = [];
  let inHeader = false;
  for (const line of lines.slice(1)) {
    if (line.startsWith('//')) {
      inHeader = true;
      header.push(line);
    } else if (inHeader) {
      break;
    }
  }
  return header.join('\n') + '\n';
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help || process.argv.length <= 2) {
    process.stdout.write(usageText());
    return;
  }
  const client = String(args.client || process.env.WB_TURING_CLIENT || 'workbuddy').trim().toLowerCase();
  const preset = CLIENT_PRESETS[client];
  if (!preset) throw new Error('unknown --client: ' + client + ' (expected workbuddy|cli|vscode)');
  const sdkDir = args.sdk || process.env.WB_TURING_SDK_DIR;
  if (!sdkDir) throw new Error('missing --sdk (path to official Turing SDK)');
  if (!args.out && !args.push) throw new Error('specify at least one of --out or --push');
  if (args.push && !args['api-key']) throw new Error('--push requires --api-key');

  const timeoutMs = Number(args['timeout-ms'] || 15000);
  const channel = optionValue(args.channel, process.env.WB_TURING_CHANNEL, preset.channel, 'channel');
  const product = optionValue(args.product, process.env.WB_TURING_PRODUCT, preset.product, 'product');
  const version = optionValue(args.version, process.env.WB_TURING_VERSION, preset.version, 'version');
  const tmfUrl = args['tmf-url'] || process.env.WB_TURING_TMF_URL || '';
  const allowMismatch = args['allow-mismatch'] === 'true' || args['allow-mismatch'] === true;
  const token = await fetchToken({
    sdkDir,
    client,
    channel,
    product,
    version,
    tmfUrl,
    allowMismatch,
    timeoutMs,
  });

  const targets = [];
  if (args.out) {
    writeAtomic(args.out, token);
    targets.push('file:' + path.resolve(args.out));
  }
  if (args.push) {
    const ttl = args.ttl !== undefined ? Number(args.ttl) : 600;
    await pushToken({
      baseUrl: args.push,
      apiKey: args['api-key'],
      uid: args.uid || '',
      token,
      ttl,
      timeoutMs,
    });
    targets.push(args.uid ? 'push:' + args.uid : 'push:global');
  }
  // Never print token contents.
  process.stdout.write(`device token ok: client=${client} len=${token.length} -> ${targets.join(', ')}\n`);
}

if (require.main === module) {
  main().catch((err) => {
    process.stderr.write('device token failed: ' + (err && err.message ? err.message : String(err)) + '\n');
    process.exit(1);
  });
}

module.exports = {
  CLIENT_PRESETS,
  readSdkVariant,
  validateSdkVariant,
  parseArgs,
  isValidToken,
  sdkCandidates,
  loadSdkModule,
  fetchToken,
  writeAtomic,
  pushToken,
  main,
};
