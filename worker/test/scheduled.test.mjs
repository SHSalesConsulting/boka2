import assert from "node:assert/strict";
import { test } from "node:test";

import worker from "../src/index.js";

const opening = "2026-11-30T19:10:00Z";
const openingMs = Date.parse(opening);
const minute = 60 * 1000;

function setup(t, statuses = []) {
  const values = new Map([["windows", JSON.stringify({ windows: [opening, opening] })]]);
  const env = {
    GITHUB_PAT: "fake",
    DATA: {
      async get(key) {
        return values.get(key);
      },
      async put(key, value) {
        values.set(key, value);
      },
    },
  };
  const dispatch = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.match(url, /\/actions\/workflows\/book\.yml\/dispatches$/);
    assert.deepEqual(JSON.parse(options.body), { ref: "main" });
    const status = statuses.shift() ?? 204;
    return new Response(status === 204 ? null : "test error", { status });
  });

  async function tick(offset) {
    let task;
    await worker.scheduled(
      { scheduledTime: openingMs + offset * minute },
      env,
      { waitUntil: (promise) => { task = promise; } },
    );
    await task;
  }

  return { tick, dispatch, values };
}

test("dispatches at opening and again at +4 min, with no repeat between them", async (t) => {
  const { tick, dispatch } = setup(t);
  await tick(-1);
  assert.equal(dispatch.mock.callCount(), 0);
  await tick(0);
  assert.equal(dispatch.mock.callCount(), 1);
  await tick(1);
  await tick(3);
  assert.equal(dispatch.mock.callCount(), 1);
  await tick(4);
  await tick(5);
  assert.equal(dispatch.mock.callCount(), 2);
});

test("retries a rejected dispatch on the next minute without skipping +4", async (t) => {
  const { tick, dispatch, values } = setup(t, [503, 204, 204]);
  await tick(0);
  assert.equal(values.has(`triggered:${opening}:0`), false);
  await tick(1);
  assert.equal(values.has(`triggered:${opening}:0`), true);
  await tick(4);
  assert.equal(dispatch.mock.callCount(), 3);
});

test("concurrent cron invocations can both dispatch before KV records the marker", async (t) => {
  const { tick, dispatch } = setup(t);
  // KV read followed by a write is not a lock. GitHub serializes booking per user.
  await Promise.all([tick(0), tick(0)]);
  assert.equal(dispatch.mock.callCount(), 2);
  await tick(1);
  assert.equal(dispatch.mock.callCount(), 2);
});

test("ignores an expired window", async (t) => {
  const { tick, dispatch } = setup(t);
  await tick(24);
  assert.equal(dispatch.mock.callCount(), 0);
});
