const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const readline = require('readline');
const log = require('electron-log');

let backendProcess = null;
let backendPort = null;

function isDev() {
  return process.env.NODE_ENV === 'development';
}

function getBackendPath() {
  if (isDev()) {
    return null;
  }
  const resourcesPath = process.resourcesPath;
  const exeName = process.platform === 'win32' ? 'banana-backend.exe' : 'banana-backend';
  return path.join(resourcesPath, 'backend', exeName);
}

function handleBackendLine(line) {
  if (!line.trim()) return;

  const match = line.match(/^LISTENING_ON:(\d+)$/);
  if (match) {
    backendPort = parseInt(match[1], 10);
    log.info(`[python-manager] Backend announced port ${backendPort}`);
    return;
  }

  const werkzeugMatch = line.match(/Running on http:\/\/127\.0\.0\.1:(\d+)/);
  if (werkzeugMatch) {
    backendPort = parseInt(werkzeugMatch[1], 10);
    log.info(`[python-manager] Backend detected on port ${backendPort} from startup logs`);
  }
  log.info(`[backend] ${line.trim()}`);
}

function spawnTaskkill(args) {
  const taskkill = spawn('taskkill', args, { windowsHide: true });
  taskkill.on('error', (error) => {
    log.warn('[python-manager] taskkill failed:', error.message);
  });
  return taskkill;
}

async function startBackend(dataRoot) {
  if (isDev()) {
    backendPort = parseInt(process.env.BACKEND_PORT || '5000', 10);
    log.info(`[python-manager] Dev mode, assuming backend on port ${backendPort}`);
    return backendPort;
  }

  const backendPath = getBackendPath();
  backendPort = null;

  const dataDir = path.join(dataRoot, 'data');
  const uploadsDir = path.join(dataRoot, 'uploads');
  const exportsDir = path.join(dataRoot, 'exports');

  const ffmpegDir = path.join(process.resourcesPath, 'ffmpeg');
  const ffmpegExe = path.join(ffmpegDir, process.platform === 'win32' ? 'ffmpeg.exe' : 'ffmpeg');
  const pathEnvSeparator = process.platform === 'win32' ? ';' : ':';

  // Finder can launch the app in /, where LazyLLM's default .temp is read-only.
  const lazyTempDir = process.env.LAZYLLM_TEMP_DIR
    ? null
    : fs.mkdtempSync(path.join(os.tmpdir(), 'banana-slides-lazyllm-'));
  const env = {
    ...process.env,
    LAZYLLM_TEMP_DIR: lazyTempDir || process.env.LAZYLLM_TEMP_DIR,
    PATH: [ffmpegDir, process.env.PATH].filter(Boolean).join(pathEnvSeparator),
    BACKEND_PORT: '0',
    DATABASE_PATH: path.join(dataDir, 'database.db'),
    UPLOAD_FOLDER: uploadsDir,
    EXPORT_FOLDER: exportsDir,
    FLASK_ENV: 'production',
    CORS_ORIGINS: '*',
    FFMPEG_PATH: ffmpegExe,
  };

  log.info(`[python-manager] Starting backend: ${backendPath} on an OS-assigned port`);

  backendProcess = spawn(backendPath, [], {
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  });

  if (lazyTempDir) {
    // Electron may quit on exit before the stdio streams close. A failed
    // spawn has no PID and emits close without exit.
    const cleanupEvent = backendProcess.pid ? 'exit' : 'close';
    backendProcess.once(cleanupEvent, () => {
      try {
        fs.rmSync(lazyTempDir, { recursive: true, force: true });
      } catch (error) {
        log.warn('[python-manager] Failed to clean LazyLLM temp directory:', error.message);
      }
    });
  }

  backendProcess.on('error', (error) => {
    log.error('[python-manager] Failed to start backend process:', error);
    backendProcess = null;
  });

  const stdoutReader = readline.createInterface({ input: backendProcess.stdout });
  stdoutReader.on('line', handleBackendLine);

  const stderrReader = readline.createInterface({ input: backendProcess.stderr });
  stderrReader.on('line', (line) => {
    if (line.trim()) {
      log.warn(`[backend:err] ${line.trim()}`);
    }
  });

  backendProcess.on('exit', (code) => {
    stdoutReader.close();
    stderrReader.close();
    log.info(`[python-manager] Backend exited with code ${code}`);
    backendProcess = null;
  });

  const resolvedPort = await waitForAnnouncedPort();
  return resolvedPort;
}

function waitForAnnouncedPort(timeoutMs = 15000) {
  if (backendPort) {
    return Promise.resolve(backendPort);
  }

  const startTime = Date.now();
  return new Promise((resolve, reject) => {
    const interval = setInterval(() => {
      if (backendPort) {
        clearInterval(interval);
        resolve(backendPort);
        return;
      }
      if (!backendProcess) {
        clearInterval(interval);
        reject(new Error('Backend exited before announcing a port'));
        return;
      }
      if (Date.now() - startTime > timeoutMs) {
        clearInterval(interval);
        reject(new Error('Backend did not announce a port in time'));
      }
    }, 100);
  });
}

function waitForBackend(port, timeoutMs = 30000) {
  const startTime = Date.now();
  return new Promise((resolve, reject) => {
    let done = false;

    function check() {
      if (done) return;

      if (Date.now() - startTime > timeoutMs) {
        done = true;
        reject(new Error('Backend startup timed out after 30s'));
        return;
      }

      let retryScheduled = false;
      const scheduleRetry = () => {
        if (done || retryScheduled) return;
        retryScheduled = true;
        setTimeout(check, 500);
      };

      const req = http.get(`http://127.0.0.1:${port}/health`, (res) => {
        if (res.statusCode === 200) {
          done = true;
          resolve();
        } else {
          res.resume();
          scheduleRetry();
        }
      });
      req.on('error', scheduleRetry);
      req.setTimeout(2000, () => {
        req.destroy();
        scheduleRetry();
      });
    }
    check();
  });
}

function stopBackend() {
  if (!backendProcess) return Promise.resolve();

  const isWin = process.platform === 'win32';
  return new Promise((resolve) => {
    const pid = backendProcess.pid;
    log.info(`[python-manager] Stopping backend (PID: ${pid})`);

    const forceKillTimer = setTimeout(() => {
      log.warn('[python-manager] Force killing backend');
      try {
        if (isWin) {
          spawnTaskkill(['/F', '/T', '/PID', String(pid)]);
        } else {
          backendProcess.kill('SIGKILL');
        }
      } catch (e) {
        log.error('[python-manager] Force kill failed:', e);
      }
      resolve();
    }, 5000);

    backendProcess.on('exit', () => {
      clearTimeout(forceKillTimer);
      resolve();
    });

    try {
      if (isWin) {
        spawnTaskkill(['/T', '/PID', String(pid)]);
      } else {
        backendProcess.kill('SIGTERM');
      }
    } catch (e) {
      clearTimeout(forceKillTimer);
      resolve();
    }
  });
}

function getPort() {
  return backendPort;
}

module.exports = { startBackend, waitForBackend, stopBackend, getPort };
