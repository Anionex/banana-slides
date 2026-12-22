const test = require('node:test');
const assert = require('node:assert/strict');
const childProcess = require('node:child_process');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { PassThrough } = require('node:stream');

test('packaged backend uses a private LazyLLM temp directory and respects overrides', async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'banana-manager-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const originalEnv = process.env;
  const originalResources = process.resourcesPath;
  t.after(() => {
    process.env = originalEnv;
    if (originalResources === undefined) delete process.resourcesPath;
    else process.resourcesPath = originalResources;
  });
  process.resourcesPath = root;
  process.env = { ...originalEnv, NODE_ENV: 'production' };
  delete process.env.LAZYLLM_TEMP_DIR;

  let failSpawn = false;
  let child;
  let tempDir;
  t.mock.method(childProcess, 'spawn', (_exe, _args, { env }) => {
    tempDir = env.LAZYLLM_TEMP_DIR;
    child = new EventEmitter();
    child.stdout = new PassThrough();
    child.stderr = new PassThrough();
    if (failSpawn) {
      process.nextTick(() => {
        child.emit('error', new Error('spawn failed'));
        child.emit('close', -1);
      });
    } else {
      child.pid = 1234;
      child.stdout.end('LISTENING_ON:12345\n');
    }
    return child;
  });
  const { startBackend } = require('./python-manager');
  await startBackend(root);
  assert.ok(path.isAbsolute(tempDir));
  assert.equal(path.dirname(tempDir), os.tmpdir());
  assert.equal(process.env.LAZYLLM_TEMP_DIR, undefined);
  fs.writeFileSync(path.join(tempDir, 'image.png'), 'test');
  child.emit('exit', 0);
  assert.equal(fs.existsSync(tempDir), false);
  child.emit('close', 0);

  process.env.LAZYLLM_TEMP_DIR = root;
  await startBackend(root);
  assert.equal(tempDir, root);
  child.emit('exit', 0);
  child.emit('close', 0);
  assert.ok(fs.existsSync(root));

  delete process.env.LAZYLLM_TEMP_DIR;
  failSpawn = true;
  await assert.rejects(startBackend(root), /exited before announcing/);
  assert.equal(fs.existsSync(tempDir), false);
});
