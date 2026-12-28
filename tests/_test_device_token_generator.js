#!/usr/bin/env node
'use strict';
// Standalone tests for scripts/device-token/generate.cjs.
//
// No real Turing SDK, network, or token is used: every SDK is a temporary
// fake module and the only HTTP server is a loopback stub in this process.
const assert = require('node:assert');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const SCRIPT = path.join(ROOT, 'scripts', 'device-token', 'generate.cjs');
const mod = require(SCRIPT);
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-device-token-gen-'));
let checks = 0;

function check(name, fn) {
  fn();
  checks++;
  console.log('[PASS] ' + name);
}

function write(rel, text) {
  const full = path.join(tmp, rel);
  fs.mkdirSync(path.dirname(full), { recursive: true });
  fs.writeFileSync(full, text);
  return full;
}

function cleanEnv(extra) {
  const env = { ...process.env };
  for (const key of ['WB_TURING_CLIENT', 'WB_TURING_SDK_DIR', 'WB_TURING_CHANNEL',
    'WB_TURING_PRODUCT', 'WB_TURING_VERSION', 'WB_TURING_TMF_URL']) {
    delete env[key];
  }
  return { ...env, ...(extra || {}) };
}

function runSync(args, extraEnv) {
  return spawnSync(process.execPath, [SCRIPT, ...args], {
    cwd: ROOT,
    env: cleanEnv(extraEnv),
    encoding: 'utf8',
    timeout: 30000,
  });
}

function runAsync(args, extraEnv) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [SCRIPT, ...args], {
      cwd: ROOT,
      env: cleanEnv(extraEnv),
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (d) => { stdout += d; });
    child.stderr.on('data', (d) => { stderr += d; });
    child.on('error', reject);
    child.on('close', (code) => resolve({ code, stdout, stderr }));
  });
}

const classicFake = [
  "'use strict';",
  "const fs = require('node:fs');",
  'module.exports = {',
  '  isSupported: () => true,',
  '  configure: (...args) => {',
  "    fs.writeFileSync(process.env.CAPTURE, JSON.stringify({",
  "      channel: args[0], productType: typeof args[1], product: args[1] === undefined ? null : args[1],",
  "      versionType: typeof args[2], version: args[2] === undefined ? null : args[2],",
  "      tmfUrl: args[4] === undefined ? null : args[4],",
  '    }));',
  '  },',
  '  fetchDeviceToken: async (options) => {',
  "    fs.writeFileSync(process.env.FETCH_CAPTURE, JSON.stringify(options));",
  "    return process.env.RETURN_TOKEN || 'v3:fake-classic-token';",
  '  },',
  '};',
  '',
].join('\n');

const shieldFake = [
  "'use strict';",
  "const fs = require('node:fs');",
  'module.exports = {',
  '  initialize: async (config) => {',
  "    fs.writeFileSync(process.env.CAPTURE, JSON.stringify(config));",
  '  },',
  '  fetchRiskDetect: async (...args) => {',
  "    fs.writeFileSync(process.env.FETCH_CAPTURE, JSON.stringify(args));",
  "    const token = process.env.RETURN_TOKEN || 'v3:fake-vscode-token';",
  '    return process.env.SHIELD_STRING === "1" ? token : { token };',
  '  },',
  '};',
  '',
].join('\n');

const shieldRawFake = [
  "'use strict';",
  "const fs = require('node:fs');",
  'module.exports = {',
  '  initialize: async (config) => {',
  "    fs.writeFileSync(process.env.CAPTURE, JSON.stringify(config));",
  '  },',
  '  syncFetchRiskDetect: (...args) => {',
  "    fs.writeFileSync(process.env.FETCH_CAPTURE, JSON.stringify(args));",
  "    return { token: process.env.RETURN_TOKEN || 'v3:fake-vscode-raw-token' };",
  '  },',
  '};',
  '',
].join('\n');

async function main() {
  const fakeClassic = write('fake-classic/index.cjs', classicFake);
  const classicDir = path.dirname(fakeClassic);
  const fakeShield = write('fake-shield/index.cjs', shieldFake);
  const shieldDir = path.dirname(fakeShield);
  const fakeShieldRaw = write('fake-shield-raw/index.cjs', shieldRawFake);
  const shieldRawDir = path.dirname(fakeShieldRaw);

  check('generator passes node --check', () => {
    const res = spawnSync(process.execPath, ['--check', SCRIPT], { encoding: 'utf8' });
    assert.strictEqual(res.status, 0, res.stderr);
  });

  check('parseArgs supports --flag value and --flag=value', () => {
    const parsed = mod.parseArgs([
      '--client=cli', '--sdk', 'C:/sdk', '--allow-mismatch', '--out', 'x.txt',
    ]);
    assert.strictEqual(parsed.client, 'cli');
    assert.strictEqual(parsed.sdk, 'C:/sdk');
    assert.strictEqual(parsed['allow-mismatch'], 'true');
    assert.strictEqual(parsed.out, 'x.txt');
  });

  check('no arguments prints usage and exits zero', () => {
    const res = runSync([], {});
    assert.strictEqual(res.status, 0, res.stderr);
    assert(res.stdout.includes('--client <workbuddy|cli|vscode>'));
  });

  check('missing --sdk fails with a clear error', () => {
    const res = runSync(['--client', 'cli', '--out', path.join(tmp, 'no-sdk.txt')], {});
    assert.strictEqual(res.status, 1);
    assert(res.stderr.includes('missing --sdk'));
  });

  check('missing SDK path fails with a clear error', () => {
    const res = runSync([
      '--sdk', path.join(tmp, 'does-not-exist'), '--out', path.join(tmp, 'no-path.txt'),
    ], {});
    assert.strictEqual(res.status, 1);
    assert(res.stderr.includes('SDK path not found'));
  });

  check('client presets pin official CN channels and product parameters', () => {
    assert.strictEqual(mod.CLIENT_PRESETS.workbuddy.channel, '109144');
    assert.strictEqual(mod.CLIENT_PRESETS.workbuddy.product, 'WorkBuddy');
    assert.strictEqual(mod.CLIENT_PRESETS.workbuddy.version, '5.13.2');
    assert.strictEqual(mod.CLIENT_PRESETS.cli.channel, '109137');
    assert.strictEqual(mod.CLIENT_PRESETS.cli.product, undefined);
    assert.strictEqual(mod.CLIENT_PRESETS.cli.version, undefined);
    assert.strictEqual(mod.CLIENT_PRESETS.vscode.channel, '109137');
    assert.strictEqual(mod.CLIENT_PRESETS.vscode.product, 'CodeBuddy');
    assert.strictEqual(mod.CLIENT_PRESETS.vscode.version, '5.1.46889733');
  });

  check('help lists all three clients and exits zero', () => {
    const res = runSync(['--help'], {});
    assert.strictEqual(res.status, 0);
    assert(res.stdout.includes('--client <workbuddy|cli|vscode>'));
    assert(res.stdout.includes('WorkBuddy'));
    assert(res.stdout.includes('109137'));
  });

  check('WorkBuddy default calls configure(109144, WorkBuddy, 5.13.2) and never logs token', () => {
    const out = path.join(tmp, 'nested', 'out-wb.txt');
    const cap = path.join(tmp, 'cap-wb.json');
    const fetchCap = path.join(tmp, 'fetch-wb.json');
    const token = 'v3:FAKE_WORKBUDDY_TOKEN_FOR_TEST';
    const res = runSync(['--sdk', classicDir, '--out', out], {
      CAPTURE: cap, FETCH_CAPTURE: fetchCap, RETURN_TOKEN: token,
    });
    assert.strictEqual(res.status, 0, res.stderr);
    const captured = JSON.parse(fs.readFileSync(cap, 'utf8'));
    assert.strictEqual(captured.channel, 109144);
    assert.strictEqual(captured.productType, 'string');
    assert.strictEqual(captured.product, 'WorkBuddy');
    assert.strictEqual(captured.versionType, 'string');
    assert.strictEqual(captured.version, '5.13.2');
    const fetchOptions = JSON.parse(fs.readFileSync(fetchCap, 'utf8'));
    assert.strictEqual(fetchOptions.includesDeviceInfo, true);
    assert.strictEqual(fetchOptions.usingCachedMessage, true);
    assert.strictEqual(fs.readFileSync(out, 'utf8').trim(), token);
    // Atomic write must leave no temp sibling behind.
    assert.deepStrictEqual(
      fs.readdirSync(path.dirname(out)).filter((name) => name.endsWith('.tmp')),
      []
    );
    assert(res.stdout.includes('client=workbuddy'));
    assert(res.stdout.includes('len=' + token.length));
    assert(!res.stdout.includes(token));
  });

  check('CLI leaves product/version undefined and uses channel 109137', () => {
    const out = path.join(tmp, 'out-cli.txt');
    const cap = path.join(tmp, 'cap-cli.json');
    const fetchCap = path.join(tmp, 'fetch-cli.json');
    const token = 'v3:FAKE_CLI_TOKEN_FOR_TEST';
    const res = runSync(['--client', 'cli', '--sdk', classicDir, '--out', out], {
      CAPTURE: cap, FETCH_CAPTURE: fetchCap, RETURN_TOKEN: token,
    });
    assert.strictEqual(res.status, 0, res.stderr);
    const captured = JSON.parse(fs.readFileSync(cap, 'utf8'));
    assert.strictEqual(captured.channel, 109137);
    assert.strictEqual(captured.productType, 'undefined');
    assert.strictEqual(captured.versionType, 'undefined');
    assert.strictEqual(fs.readFileSync(out, 'utf8').trim(), token);
    assert(res.stdout.includes('client=cli'));
    assert(!res.stdout.includes(token));
  });

  check('VSCode calls initialize + fetchRiskDetect(true, true) with CodeBuddy 5.1.46889733', () => {
    const out = path.join(tmp, 'out-vs.txt');
    const cap = path.join(tmp, 'cap-vs.json');
    const fetchCap = path.join(tmp, 'fetch-vs.json');
    const token = 'v3:FAKE_VSCODE_TOKEN_FOR_TEST';
    const res = runSync(['--client', 'vscode', '--sdk', shieldDir, '--out', out], {
      CAPTURE: cap, FETCH_CAPTURE: fetchCap, RETURN_TOKEN: token,
    });
    assert.strictEqual(res.status, 0, res.stderr);
    assert.deepStrictEqual(JSON.parse(fs.readFileSync(cap, 'utf8')), {
      channelId: 109137, productName: 'CodeBuddy',
      productVersion: '5.1.46889733', enableKeyChainStorage: false,
    });
    assert.deepStrictEqual(JSON.parse(fs.readFileSync(fetchCap, 'utf8')), [true, true]);
    assert.strictEqual(fs.readFileSync(out, 'utf8').trim(), token);
    assert(res.stdout.includes('client=vscode'));
    assert(!res.stdout.includes(token));
  });

  check('VSCode accepts a plain string result as well as {token}', () => {
    const out = path.join(tmp, 'out-vs-string.txt');
    const token = 'v3:FAKE_VSCODE_STRING_TOKEN';
    const res = runSync(['--client', 'vscode', '--sdk', shieldDir, '--out', out], {
      CAPTURE: path.join(tmp, 'cap-vs2.json'),
      FETCH_CAPTURE: path.join(tmp, 'fetch-vs2.json'),
      RETURN_TOKEN: token, SHIELD_STRING: '1',
    });
    assert.strictEqual(res.status, 0, res.stderr);
    assert.strictEqual(fs.readFileSync(out, 'utf8').trim(), token);
  });

  check('VSCode raw addon API syncFetchRiskDetect is supported', () => {
    const out = path.join(tmp, 'out-vs-raw.txt');
    const cap = path.join(tmp, 'cap-vs-raw.json');
    const token = 'v3:FAKE_VSCODE_RAW_TOKEN';
    const res = runSync(['--client', 'vscode', '--sdk', shieldRawDir, '--out', out], {
      CAPTURE: cap, FETCH_CAPTURE: path.join(tmp, 'fetch-vs-raw.json'), RETURN_TOKEN: token,
    });
    assert.strictEqual(res.status, 0, res.stderr);
    assert.strictEqual(fs.readFileSync(out, 'utf8').trim(), token);
    assert.deepStrictEqual(JSON.parse(fs.readFileSync(cap, 'utf8')).channelId, 109137);
  });

  check('invalid SDK token fails without writing output or leaking it', () => {
    const out = path.join(tmp, 'out-bad.txt');
    const bad = 'v3:bad token with spaces';
    const res = runSync(['--client', 'cli', '--sdk', classicDir, '--out', out], {
      CAPTURE: path.join(tmp, 'cap-bad.json'),
      FETCH_CAPTURE: path.join(tmp, 'fetch-bad.json'),
      RETURN_TOKEN: bad,
    });
    assert.notStrictEqual(res.status, 0);
    assert(res.stderr.includes('invalid token'));
    assert(!fs.existsSync(out));
    assert(!res.stdout.includes(bad) && !res.stderr.includes(bad));
  });

  check('accepts 38KB and 96KB v3 tokens and rejects >128KiB token', () => {
    assert.strictEqual(mod.isValidToken('v3:' + 'A'.repeat(38319)), true);
    assert.strictEqual(mod.isValidToken('v3:' + 'A'.repeat(98301)), true);
    assert.strictEqual(mod.isValidToken('v3:' + 'A'.repeat(131072)), false);
  });

  check('rejects overseas SDK on domestic channel unless --allow-mismatch', () => {
    const mismatchDir = path.join(tmp, 'fake-overseas');
    fs.mkdirSync(path.join(mismatchDir, 'build', 'Release'), { recursive: true });
    fs.writeFileSync(path.join(mismatchDir, 'index.cjs'), classicFake);
    fs.writeFileSync(
      path.join(mismatchDir, 'build', 'Release', 'turing-sdk-variant.json'),
      JSON.stringify({ variant: 'overseas' })
    );
    const out = path.join(tmp, 'out-mismatch-overseas.txt');
    const denied = runSync(['--sdk', mismatchDir, '--channel', '109144', '--out', out], {
      CAPTURE: path.join(tmp, 'cap-mm1.json'),
      FETCH_CAPTURE: path.join(tmp, 'fetch-mm1.json'),
    });
    assert.notStrictEqual(denied.status, 0);
    assert(denied.stderr.includes('variant mismatch'));
    assert(!fs.existsSync(out));
    const allowed = runSync(['--sdk', mismatchDir, '--channel', '109144', '--allow-mismatch', '--out', out], {
      CAPTURE: path.join(tmp, 'cap-mm2.json'),
      FETCH_CAPTURE: path.join(tmp, 'fetch-mm2.json'),
    });
    assert.strictEqual(allowed.status, 0, allowed.stderr);
    assert(fs.existsSync(out));
  });

  check('rejects domestic SDK on overseas channel unless --allow-mismatch', () => {
    const mismatchDir = path.join(tmp, 'fake-domestic');
    fs.mkdirSync(path.join(mismatchDir, 'build', 'Release'), { recursive: true });
    fs.writeFileSync(path.join(mismatchDir, 'index.cjs'), classicFake);
    fs.writeFileSync(
      path.join(mismatchDir, 'build', 'Release', 'turing-sdk-variant.json'),
      JSON.stringify({ variant: 'domestic' })
    );
    const out = path.join(tmp, 'out-mismatch-domestic.txt');
    const denied = runSync(['--sdk', mismatchDir, '--channel', '400111', '--out', out], {
      CAPTURE: path.join(tmp, 'cap-mm3.json'),
      FETCH_CAPTURE: path.join(tmp, 'fetch-mm3.json'),
    });
    assert.notStrictEqual(denied.status, 0);
    assert(denied.stderr.includes('variant mismatch'));
    assert(!fs.existsSync(out));
    const allowed = runSync([
      '--sdk', mismatchDir, '--channel', '400111', '--allow-mismatch', '--out', out,
    ], {
      CAPTURE: path.join(tmp, 'cap-mm4.json'),
      FETCH_CAPTURE: path.join(tmp, 'fetch-mm4.json'),
    });
    assert.strictEqual(allowed.status, 0, allowed.stderr);
    assert(fs.existsSync(out));
  });

  check('official CLI/VSCode directory layouts resolve known SDK candidates', () => {
    const cliPkg = path.join(tmp, 'cli-pkg');
    const cliNative = path.join(cliPkg, 'vendor', 'turing', 'win32-x64', 'turing_sdk.node');
    fs.mkdirSync(path.dirname(cliNative), { recursive: true });
    fs.writeFileSync(cliNative, '');
    assert(mod.sdkCandidates(cliPkg).includes(cliNative));
    const cliNativeDir = path.dirname(cliNative);
    assert(mod.sdkCandidates(cliNativeDir).includes(cliNative));

    const vsRoot = path.join(tmp, 'vscode-ext');
    const vsShield = path.join(vsRoot, 'native', 'turing-shield');
    const vsLib = path.join(vsShield, 'lib', 'index.js');
    fs.mkdirSync(path.dirname(vsLib), { recursive: true });
    fs.writeFileSync(vsLib, '');
    assert(mod.sdkCandidates(vsShield).includes(vsLib));
    assert(mod.sdkCandidates(vsRoot).includes(vsLib));
  });

  await (async () => {
    const received = [];
    const server = http.createServer((req, res) => {
      let body = '';
      req.on('data', (chunk) => { body += chunk; });
      req.on('end', () => {
        received.push({ method: req.method, url: req.url, auth: req.headers.authorization, body });
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end('{"ok":true}');
      });
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    try {
      const port = server.address().port;
      const token = 'v3:FAKE_PUSH_TOKEN_FOR_TEST';
      const res = await runAsync([
        '--client', 'cli', '--sdk', classicDir, '--uid', 'acct-1', '--ttl', '600',
        '--push', 'http://127.0.0.1:' + port, '--api-key', 'test-api-key',
      ], {
        CAPTURE: path.join(tmp, 'cap-push.json'),
        FETCH_CAPTURE: path.join(tmp, 'fetch-push.json'),
        RETURN_TOKEN: token,
      });
      assert.strictEqual(res.code, 0, res.stderr);
      assert.strictEqual(received.length, 1);
      assert.strictEqual(received[0].method, 'PUT');
      assert.strictEqual(received[0].url, '/settings/device-token/accounts/acct-1');
      assert.strictEqual(received[0].auth, 'Bearer test-api-key');
      assert.deepStrictEqual(JSON.parse(received[0].body), { token, ttl_seconds: 600 });
      assert(res.stdout.includes('push:acct-1'));
      assert(!res.stdout.includes(token));

      const globalToken = 'v3:FAKE_GLOBAL_PUSH_TOKEN';
      const res2 = await runAsync([
        '--client', 'cli', '--sdk', classicDir,
        '--push', 'http://127.0.0.1:' + port + '/', '--api-key', 'test-api-key',
      ], {
        CAPTURE: path.join(tmp, 'cap-push2.json'),
        FETCH_CAPTURE: path.join(tmp, 'fetch-push2.json'),
        RETURN_TOKEN: globalToken,
      });
      assert.strictEqual(res2.code, 0, res2.stderr);
      assert.strictEqual(received.length, 2);
      assert.strictEqual(received[1].method, 'PUT');
      assert.strictEqual(received[1].url, '/settings/device-token');
      assert.deepStrictEqual(JSON.parse(received[1].body), {
        token: globalToken, ttl_seconds: 600,
      });
      assert(res2.stdout.includes('push:global'));
      assert(!res2.stdout.includes(globalToken));
      checks++;
      console.log('[PASS] push uses per-account and global endpoints with token, TTL and auth');
    } finally {
      await new Promise((resolve) => server.close(resolve));
    }
  })();

  console.log('PASS ' + checks + ' checks');
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exitCode = 1;
}).finally(() => {
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch (_err) {}
});
