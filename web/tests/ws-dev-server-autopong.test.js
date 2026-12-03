'use strict';

/**
 * Spec for the webpack-dev-server WebSocket started by `npm run dev`.
 *
 * A peer that completes the upgrade, then sends Ping frames and stops reading,
 * makes ws buffer automatic Pong frames on the server socket. These tests fail
 * while that buffer can grow without a pending-pong cap. They pass once the
 * server stops accepting unbounded automatic pongs (ws 8.23.0 does this).
 *
 * Run from web/: node --test tests/ws-dev-server-autopong.test.js
 */

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const net = require('node:net');
const os = require('node:os');
const { after, before, describe, test } = require('node:test');
const webpack = require('webpack');
const WebpackDevServer = require('webpack-dev-server');
const configFactory = require('../webpack.config.js');

const PONG_BUFFER_LIMIT = 1024 * 1024;

function maskedFrame(opcode, payload) {
  const mask = crypto.randomBytes(4);
  const body = Buffer.from(payload);
  const header = Buffer.alloc(6);
  header[0] = 0x80 | opcode;
  header[1] = 0x80 | body.length;
  mask.copy(header, 2);
  for (let i = 0; i < body.length; i++) body[i] ^= mask[i & 3];
  return Buffer.concat([header, body]);
}

function peerHosts() {
  const hosts = [];
  for (const addrs of Object.values(os.networkInterfaces())) {
    for (const addr of addrs || []) {
      if (addr.family === 'IPv4' && !addr.internal) hosts.push(addr.address);
    }
  }
  hosts.push('127.0.0.1');
  return hosts;
}

function openPeer(port, host) {
  return new Promise((resolve, reject) => {
    const sock = net.connect({ host, port });
    const timer = setTimeout(() => {
      sock.destroy();
      reject(new Error(`handshake timed out for ${host}:${port}`));
    }, 3000);
    sock.once('error', (err) => {
      clearTimeout(timer);
      reject(err);
    });
    sock.once('connect', () => {
      const key = crypto.randomBytes(16).toString('base64');
      const hostHeader = `${host}:${port}`;
      sock.write(
        `GET /ws HTTP/1.1\r\n` +
          `Host: ${hostHeader}\r\n` +
          `Upgrade: websocket\r\n` +
          `Connection: Upgrade\r\n` +
          `Sec-WebSocket-Key: ${key}\r\n` +
          `Sec-WebSocket-Version: 13\r\n` +
          `Origin: http://${hostHeader}\r\n` +
          `\r\n`
      );
    });
    let buf = Buffer.alloc(0);
    sock.on('data', (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      if (buf.indexOf('\r\n\r\n') === -1) return;
      clearTimeout(timer);
      sock.removeAllListeners('data');
      sock.pause();
      resolve({
        sock,
        host,
        status: buf.toString('utf8', 0, buf.indexOf('\r\n')),
      });
    });
  });
}

async function connectPeer(port) {
  let lastError;
  for (const host of peerHosts()) {
    try {
      const peer = await openPeer(port, host);
      if (peer.status.startsWith('HTTP/1.1 101')) return peer;
      peer.sock.destroy();
      lastError = new Error(`${host} responded ${peer.status}`);
    } catch (err) {
      lastError = err;
    }
  }
  throw lastError || new Error('no WebSocket upgrade succeeded');
}

function bufferedPongs(clients) {
  let max = 0;
  for (const client of clients) {
    const socket = client._socket;
    if (socket && !socket.destroyed && socket.writableLength > max) {
      max = socket.writableLength;
    }
  }
  return max;
}

async function floodPings(sock, clients, answerHeartbeat) {
  sock.on('error', () => {});
  const ping = maskedFrame(0x9, Buffer.alloc(125, 0x61));
  const pong = maskedFrame(0x0a, Buffer.alloc(0));
  const deadline = Date.now() + 4000;
  let maxWritable = 0;
  let sent = 0;
  while (Date.now() < deadline && !sock.destroyed && maxWritable < PONG_BUFFER_LIMIT) {
    let ok = true;
    try {
      if (answerHeartbeat && sent % 40 === 0) sock.write(pong);
      ok = sock.write(ping);
      sent++;
    } catch {
      break;
    }
    if (sent % 2000 === 0) {
      const queued = bufferedPongs(clients);
      if (queued > maxWritable) maxWritable = queued;
    }
    if (!ok) {
      await Promise.race([
        new Promise((resolve) => sock.once('drain', resolve)),
        new Promise((resolve) => setTimeout(resolve, 100)),
      ]);
      const queued = bufferedPongs(clients);
      if (queued > maxWritable) maxWritable = queued;
    }
  }
  const queued = bufferedPongs(clients);
  if (queued > maxWritable) maxWritable = queued;
  return { maxWritable, sent };
}

describe('webpack dev server automatic pongs', { concurrency: false }, () => {
  let server;
  let port;

  before(async () => {
    const productConfig = configFactory({}, { mode: 'development' });
    const compiler = webpack({
      ...productConfig,
      infrastructureLogging: { level: 'error' },
      stats: 'errors-only',
    });
    server = new WebpackDevServer(productConfig.devServer, compiler);
    await server.start();
    const address = server.server.address();
    assert.equal(typeof address, 'object');
    port = address.port;
  });

  after(async () => {
    if (server) await server.stop();
  });

  test('should keep the pong buffer bounded when a peer sends pings and stops reading', async () => {
    const peer = await connectPeer(port);
    try {
      const clients = server.webSocketServer.clients;
      assert.equal(clients.length, 1);
      assert.equal(clients[0]._autoPong, true);
      const { maxWritable, sent } = await floodPings(peer.sock, clients, false);
      assert.ok(
        maxWritable < PONG_BUFFER_LIMIT,
        `peer ${peer.host} sent ${sent} pings without reading; dev server buffered ${maxWritable} bytes`
      );
    } finally {
      peer.sock.destroy();
    }
  });

  test('should keep the pong buffer bounded when that peer also answers the dev server heartbeat', async () => {
    const peer = await connectPeer(port);
    try {
      const clients = server.webSocketServer.clients;
      assert.equal(clients.length, 1);
      assert.equal(clients[0]._autoPong, true);
      const { maxWritable, sent } = await floodPings(peer.sock, clients, true);
      assert.ok(
        maxWritable < PONG_BUFFER_LIMIT,
        `peer ${peer.host} sent ${sent} pings without reading and answered heartbeats; dev server buffered ${maxWritable} bytes`
      );
    } finally {
      peer.sock.destroy();
    }
  });
});
