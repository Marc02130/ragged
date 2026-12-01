/**
 * @jest-environment node
 *
 * The dev server is started in a child process. Jest's module sandbox cannot
 * host webpack's dynamic imports, and the child is the process whose queued
 * Pong bytes are measured.
 */
import { spawn } from "child_process";
import path from "path";

describe("webpack dev server automatic pong queue", () => {
  it("should keep queued automatic pongs bounded when a peer stops reading", async () => {
    const runner = path.join(__dirname, "ws-autopong-bound.runner.js");
    const result = await new Promise<{ code: number | null; output: string }>(
      (resolve, reject) => {
        const child = spawn(process.execPath, [runner], {
          cwd: path.join(__dirname, ".."),
          env: process.env,
        });
        let output = "";
        child.stdout.on("data", (chunk: Buffer) => {
          output += chunk.toString("utf8");
        });
        child.stderr.on("data", (chunk: Buffer) => {
          output += chunk.toString("utf8");
        });
        child.on("error", reject);
        child.on("close", (code) => resolve({ code, output }));
      },
    );

    if (result.code !== 0) {
      throw new Error(
        `dev server queued unbounded automatic pongs (exit ${result.code}):\n${result.output}`,
      );
    }
  }, 60_000);
});
