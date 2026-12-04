"use strict";

/**
 * Drives the webpack dev server from web/webpack.config.js and exits 1 while
 * a peer that stops reading can grow queued automatic Pong data without a bound.
 */

const crypto = require("crypto");
const net = require("net");
const os = require("os");
const path = require("path");

const webpack = require("webpack");
const WebpackDevServer = require("webpack-dev-server");
const configFactory = require("../webpack.config.js");

const PONG_QUEUE_LIMIT = 32 * 1024;
const MAX_PINGS = 100000;
const PING_PAYLOAD = Buffer.alloc(125, 0x61);

function nonLoopbackAddress() {
  for (const entries of Object.values(os.networkInterfaces())) {
    for (const entry of entries || []) {
      if (entry.family === "IPv4" && !entry.internal) return entry.address;
    }
  }
  return undefined;
}

function maskedFrame(opcode, payload) {
  const mask = crypto.randomBytes(4);
  const body = Buffer.alloc(payload.length);
  for (let i = 0; i < payload.length; i++) body[i] = payload[i] ^ mask[i % 4];
  return Buffer.concat([
    Buffer.from([0x80 | opcode, 0x80 | payload.length]),
    mask,
    body,
  ]);
}

function openSocket(host, port) {
  return new Promise((resolve, reject) => {
    const socket = net.connect({ host, port });
    const key = crypto.randomBytes(16).toString("base64");
    const hostHeader = `${host}:${port}`;
    let received = Buffer.alloc(0);
    const fail = (error) => {
      socket.destroy();
      reject(error);
    };
    socket.once("error", fail);
    socket.on("data", (chunk) => {
      received = Buffer.concat([received, chunk]);
      if (!received.includes("\r\n\r\n")) return;
      const head = received.toString("utf8", 0, received.indexOf("\r\n\r\n"));
      socket.removeAllListeners("data");
      if (!head.startsWith("HTTP/1.1 101")) {
        fail(new Error(`websocket handshake rejected:\n${head}`));
        return;
      }
      socket.pause();
      socket.setNoDelay(true);
      resolve(socket);
    });
    socket.write(
      `GET /ws HTTP/1.1\r\n` +
        `Host: ${hostHeader}\r\n` +
        `Upgrade: websocket\r\n` +
        `Connection: Upgrade\r\n` +
        `Sec-WebSocket-Key: ${key}\r\n` +
        `Sec-WebSocket-Version: 13\r\n` +
        `Origin: http://${hostHeader}\r\n` +
        `\r\n`,
    );
  });
}

async function floodUntil(socket, shouldStop) {
  const ping = maskedFrame(0x9, PING_PAYLOAD);
  const pong = maskedFrame(0xa, Buffer.alloc(0));
  const keepAlive = setInterval(() => {
    if (!socket.destroyed) socket.write(pong);
  }, 200);
  try {
    let sent = 0;
    while (sent < MAX_PINGS && !socket.destroyed && !shouldStop()) {
      for (let n = 0; n < 2000 && sent < MAX_PINGS; n += 1, sent += 1) {
        socket.write(ping);
        if (sent % 40 === 0) socket.write(pong);
      }
      await new Promise((resolve) => setImmediate(resolve));
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
    return sent;
  } finally {
    clearInterval(keepAlive);
  }
}

async function main() {
  const config = configFactory({}, { mode: "development" });
  config.mode = "development";
  config.plugins = (config.plugins || []).filter(
    (plugin) => plugin.constructor.name !== "ForkTsCheckerWebpackPlugin",
  );
  const compiler = webpack(config);
  const server = new WebpackDevServer({ ...config.devServer, port: 0 }, compiler);
  let peakWhileOpen = 0;
  try {
    await server.start();
    const address = server.server.address();
    if (!address || typeof address === "string") {
      throw new Error("dev server did not bind a TCP port");
    }
    const clients = server.webSocketServer && server.webSocketServer.clients;
    if (!clients) throw new Error("dev server did not create a WebSocket server");
    const originalPush = clients.push.bind(clients);
    clients.push = (client) => {
      client.on("ping", () => {
        if (client.readyState === 1 && client.bufferedAmount > peakWhileOpen) {
          peakWhileOpen = client.bufferedAmount;
        }
      });
      return originalPush(client);
    };

    const target = nonLoopbackAddress() || "127.0.0.1";
    console.log(
      JSON.stringify({
        listen: address,
        target,
        webSocketServer: server.options.webSocketServer,
        host: server.options.host,
      }),
    );
    const socket = await openSocket(target, address.port);
    try {
      const sent = await floodUntil(socket, () => peakWhileOpen > PONG_QUEUE_LIMIT);
      console.log(JSON.stringify({ sent, peakWhileOpen, limit: PONG_QUEUE_LIMIT }));
    } finally {
      socket.destroy();
    }
  } finally {
    await server.stop();
  }

  if (peakWhileOpen > PONG_QUEUE_LIMIT) {
    console.error(
      `queued automatic pongs reached ${peakWhileOpen} bytes (limit ${PONG_QUEUE_LIMIT})`,
    );
    process.exit(1);
  }
  process.exit(0);
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 2;
});
