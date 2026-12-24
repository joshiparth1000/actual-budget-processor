// Exercise the real event handlers without a browser, network or receipt images.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

class Element {
  children = [];
  dataset = {};
  value = "";
  textContent = "";
  append(...items) {
    this.children.push(...items);
  }
  replaceChildren(...items) {
    this.children = items;
    this.textContent = "";
  }
  add(item) {
    this.append(item);
  }
  setAttribute(k, v) {
    this[k] = v;
  }
  scrollIntoView() {}
  setPointerCapture() {}
  getBoundingClientRect() {
    return { left: 0, top: 0, width: 100, height: 100 };
  }
  getContext() {
    return { fillRect() {}, drawImage() {}, translate() {}, rotate() {} };
  }
  toDataURL() {
    return "data:image/jpeg;base64,synthetic";
  }
}
const html = readFileSync(
  new URL("../budget/receipt_ui/index.html", import.meta.url),
  "utf8",
);
const controls = Object.fromEntries(
  [...html.matchAll(/id="([^"]+)"/g)].map((m) => [m[1], new Element()]),
);
const $ = (id) => controls[id];
globalThis.document = {
  getElementById: $,
  createElement: () => new Element(),
  addEventListener() {},
};
globalThis.window = { addEventListener() {} };
globalThis.location = { hash: "" };
globalThis.history = { replaceState() {} };
globalThis.sessionStorage = { getItem() {}, removeItem() {} };
globalThis.Option = Element;
globalThis.createImageBitmap = async () => ({
  width: 100,
  height: 100,
  close() {},
});
globalThis.confirm = () => true;
const purchase = {
  id: "tx",
  merchant: "Shop",
  amount: 1234,
  accountName: "Checking",
  date: "2026-01-01",
  category: "Food",
};
let calls = 0,
  duplicate = false;
globalThis.fetch = async (url) => {
  let data;
  if (url.endsWith("/search"))
    data = { matches: [purchase], categories: { food: "Food" }, accounts: {} };
  else if (url.endsWith("/extract")) {
    calls++;
    data = duplicate
      ? { duplicate: "other", previous: [] }
      : {
          fingerprint: "fp",
          overlap: [1],
          learning: [
            { enabled: true, reason: "Recognizable product name." },
            { enabled: false, reason: "This store only." },
          ],
          draft: {
            merchant: "Shop",
            total: 1234,
            date: purchase.date,
            items: [1, 2].map((page) => ({
              page,
              name: "tea",
              cents: 617,
              quantity: 2,
              unit_cents: 300,
              category: "food",
            })),
            adjustments: [],
          },
        };
  } else if (url.endsWith("/totals"))
    data = {
      overlap: [],
      lines: [],
      issues: [],
      breakdown: [
        {
          price: 617,
          adjustments: {},
          total: 617,
          quantity_note: "Using the entered amount of $6.17.",
        },
      ],
    };
  else throw Error("Unexpected request " + url);
  return { ok: true, status: 200, json: async () => data };
};
await import("../budget/receipt_ui/receipt.js");
const page = () => $("pages").children[0];
const tool = (name) =>
  page()
    .children[2].children.find((b) => b.textContent === name)
    .onclick();
async function extract() {
  $("consent").checked = true;
  await $("extract").onclick();
}

test("interrupted mask blocks extraction and page changes clear draft and selection", async () => {
  $("files").files = [{ size: 1, type: "image/jpeg" }];
  await $("files").onchange();
  tool("Mask");
  const point = { pointerId: 1, clientX: 5, clientY: 5 };
  const c = page().children[1];
  c.onpointerdown(point);
  c.onpointercancel(point);
  tool("Rotate");
  await extract();
  assert.equal(calls, 0);
  assert.match($("status").textContent, /Finish the mask/);
  const next = page().children[1];
  next.onpointerdown(point);
  next.onpointerup({ ...point, clientX: 35, clientY: 35 });
  await $("search").onclick();
  $("matches").children[0].onclick();
  await extract();
  assert.equal(calls, 1);
  assert.equal($("editor").hidden, false);
  const first = $("items").children[0];
  const scope = first.children[2].children[2].children[0];
  assert.equal(scope.checked, true);
  assert.equal(
    $("items").children[1].children[2].children[2].children[0].checked,
    false,
  );
  assert.match(first.children[2].children[3].textContent, /Suggested on/);
  scope.checked = false;
  scope.onchange();
  $("notes").onchange();
  assert.equal(scope.checked, false);
  assert.match(first.children[2].children[3].textContent, /Your choice/);
  assert.equal($("preview").disabled, true);
  assert.match($("blockers").children[1].textContent, /repeated items/);
  $("overlapChecked").checked = true;
  $("overlapChecked").onchange();
  assert.equal($("preview").disabled, false);
  await new Promise((resolve) => setTimeout(resolve, 350));
  assert.equal($("preview").disabled, false);
  assert.equal(first.children[0].children.length, 3);
  assert.match(first.children[1].children.at(-1).textContent, /entered amount/);
  assert.match(first.children[2].children.at(-1).textContent, /Unit price/);
  tool("Rotate");
  assert.equal($("editor").hidden, true);
  assert.equal($("items").children.length, 0);
  assert.equal($("selected").textContent, "");
  assert.equal($("consent").checked, false);
});
test("duplicate clears unrelated match", async () => {
  duplicate = true;
  await $("search").onclick();
  $("matches").children[0].onclick();
  await extract();
  assert.equal($("matches").children[0]["aria-pressed"], "false");
  assert.equal($("editor").hidden, true);
  assert.match($("status").textContent, /original transaction/);
});

test("balanced adjustments use the matched date, skip redundant confirmation, default tax to yes", async () => {
  await $("search").onclick();
  $("matches").children[0].onclick();
  $("manual").onclick();
  const grid = $("items").children[0].children[0];
  function change(field, value) {
    field.value = value;
    field.oninput();
  }
  change(grid.children[0].children[0], "Tea");
  change(grid.children[1].children[0], "12.00");
  const category = grid.children[2].children[0];
  category.value = "food";
  category.onchange();
  assert.equal($("items").className, "");
  $("adjust").onclick();
  assert.equal($("items").className, "with-tax");
  const tax = $("items").children[0].children[2].children[1].children[0];
  assert.equal(tax.value, "yes");
  tax.value = "no";
  tax.onchange();
  change(
    $("adjustments").children[0].children[0].children[1].children[0],
    "0.34",
  );
  change($("date"), "");
  assert.equal($("preview").disabled, false);
  assert.equal($("date").value, purchase.date);
  assert.match($("dateHint").textContent, /selected transaction/);
  change($("date"), "2025-12-29");
  assert.equal($("date").value, "2025-12-29");
  $("notes").onchange();
  assert.equal($("preview").disabled, false);
  assert.equal($("blockers").hidden, true);
  $("adjust").onclick();
  assert.equal(
    $("items").children[0].children[2].children[1].children[0].value,
    "no",
  );
  assert.match($("blockers").children[1].textContent, /nonzero/);
});
