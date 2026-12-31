import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { readInfo } from "../src/info.mjs";

function keyed() {
  const dir = mkdtempSync(join(tmpdir(), "likyly-info-"));
  mkdirSync(join(dir, ".likyly"));
  writeFileSync(join(dir, ".likyly/credentials.env"), "LIKYLY_DEVELOPER_KEY=lk_dev\n");
  return dir;
}

function api(orderLimits) {
  const plan = (p, products, orders) => ({ plan: p, product_limit: products, monthly_order_limit: orders, index_limit: 1, analytics_detail: true });
  const body = {
    plan: "free", limits: plan("free", 50, orderLimits[0]),
    usage: { product_count: 8, order_count: 3 },
    plans: [plan("free", 50, orderLimits[0]), plan("pro", 2000, orderLimits[1])],
  };
  return async () => ({ status: 200, ok: true, json: async () => body });
}

test("info: outside Shopify there is no order limit, and no orders row", async () => {
  const r = await readInfo({ dir: keyed(), fetchImpl: api([null, null]) });
  assert.equal(r.ok, true);
  const keys = r.report.limits.map((l) => l.key);
  assert.ok(keys.includes("product_limit"));
  assert.ok(!keys.includes("monthly_order_limit"));
});

test("info: a Shopify shop keeps its orders row", async () => {
  const r = await readInfo({ dir: keyed(), fetchImpl: api([50, 500]) });
  const orders = r.report.limits.find((l) => l.key === "monthly_order_limit");
  assert.deepEqual(orders.values, { free: 50, pro: 500 });
  assert.equal(orders.used, 3);
});
