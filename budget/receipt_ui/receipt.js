import { capture } from "./pages.js";
const $ = (id) => document.getElementById(id);
function el(tag, text = "", className = "") {
  return Object.assign(document.createElement(tag), {
    textContent: text,
    className,
  });
}
function button(text, fn) {
  return Object.assign(el("button", text), { onclick: fn });
}
function label(name, input) {
  const l = el("label", name);
  l.append(input);
  return l;
}
function select(values, value, change) {
  const node = el("select");
  for (const [key, name] of Object.entries(values))
    node.add(new Option(name, key));
  node.value = value;
  node.onchange = () => change(node.value);
  return node;
}
const dollars = (cents) => (cents / 100).toFixed(2);
const money = (cents) =>
  new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(
    cents / 100,
  );
function cents(raw) {
  const text = raw.trim();
  if (!text) return 0;
  if (!/^-?\d{1,7}(\.\d{0,2})?$/.test(text)) return NaN;
  return Math.round(Number(text) * 100);
}
let session = "",
  expires = 0,
  started = 0,
  busy = false,
  selected = null,
  cats = {},
  accounts = {},
  draft = null,
  image = "",
  proof = "",
  timer;
const status = (text) => {
  $("status").textContent = text;
};
$("status").onclick = () => status("");
async function request(op, data = {}) {
  const response = await fetch("/receipts/" + op, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Receipt-Session": session,
    },
    body: JSON.stringify(data),
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
  });
  const result = await response.json();
  if (response.status === 410) {
    end("Session expired. Request another link.");
    throw Error(result.detail);
  }
  if (!response.ok) throw Error(result.detail || "Request failed.");
  if (result.remaining !== undefined)
    expires = Math.max(expires, Date.now() + result.remaining * 1000);
  return result;
}
function end(message) {
  session = "";
  clearInterval(timer);
  sessionStorage.setItem("receiptStatus", message);
  location.replace("/receipts?done");
}
async function run(action, message = "Working…") {
  if (busy) return;
  busy = true;
  status(message);
  $("workspace").inert = true;
  try {
    await action();
    if ($("status").textContent === message) status("");
  } catch (e) {
    status(e.message || "Please try again.");
  } finally {
    busy = false;
    $("workspace").inert = false;
  }
}
function clock() {
  const left = Math.ceil((expires - Date.now()) / 1000);
  if (left <= 0) {
    end("Session expired. Temporary data was discarded.");
    return;
  }
  $("clock").textContent =
    Math.floor(left / 60) +
    "m " +
    String(left % 60).padStart(2, "0") +
    "s left";
  $("clock").className = left <= 120 ? "bad" : "";
  if (left <= 120 && !$("status").textContent)
    status(
      "Session ending soon. Save or stay active. Maximum session length is one hour.",
    );
  $("extend").disabled = Date.now() - started > 45 * 60000;
}
let touched = 0;
function activity() {
  if (session && !busy && Date.now() - touched > 30000) {
    touched = Date.now();
    request("touch").catch(() => status("Could not extend this session."));
  }
}
for (const event of ["input", "pointerdown", "keydown"])
  document.addEventListener(event, activity);
$("extend").onclick = () => run(() => request("touch"));
$("request").onclick = () =>
  run(async () => {
    const r = await request("request");
    if (!r.requested)
      return status(
        "Link requests are limited to one per minute and five per hour. Check your inbox or try again later.",
      );
    $("request").disabled = true;
    status("Check your review inbox. Please allow a minute for delivery.");
  });
function cancel() {
  run(async () => {
    await request("cancel");
    end("Review discarded. Your budget is unchanged.");
  });
}
$("cancel").onclick = $("reject").onclick = cancel;
function invalidate() {
  proof = "";
  $("final").hidden = true;
  $("revision").checked = false;
}
function clearDraft() {
  clearTimeout(delay);
  sequence++;
  invalidate();
  image = "";
  draft = null;
  $("editor").hidden = true;
  for (const id of [
    "items",
    "adjustments",
    "balance",
    "summary",
    "warning",
    "difference",
  ])
    $(id).replaceChildren();
  for (const id of ["merchant", "date", "number", "total"]) $(id).value = "";
  $("notes").value = "minimal";
  $("balance").replaceChildren();
  showOverlaps([]);
}
const pages = capture($, el, button, run, () => {
  if (!draft) return;
  clearDraft();
  choose(null);
  status("Pages changed. Extract again or enter items manually.");
});
function showOverlaps(rows) {
  $("verifyOverlap").hidden = !rows.length;
  $("warning").textContent = rows.length
    ? "Check possible overlapping items at rows " +
      rows.map((n) => n + 1).join(", ") +
      "."
    : "";
}
function options(values, empty) {
  return { "": empty, ...values };
}
function choose(x) {
  selected = x;
  invalidate();
  $("selected").textContent = x
    ? [x.merchant, money(x.amount), x.date, x.accountName, x.category].join(
        " · ",
      )
    : "";
  for (const b of $("matches").children)
    b.setAttribute("aria-pressed", String(b.dataset.id === x?.id));
  $("filters").open = !x;
  if (draft && x && !draft.merchant.trim())
    $("merchant").value = draft.merchant = x.merchant;
  if (draft) balance();
}
async function search(automatic = false) {
  const data = automatic
    ? {
        merchant: draft.merchant,
        date: draft.date,
        amount:
          draft.total +
          draft.adjustments
            .filter((a) => a.kind === "payment")
            .reduce((sum, a) => sum + a.cents, 0),
        account: $("account").value,
        automatic: true,
      }
    : {
        merchant: $("query").value,
        amount: cents($("amount").value),
        date: $("when").value,
        account: $("account").value,
      };
  if (!Number.isInteger(data.amount))
    throw Error("Enter an amount with up to two decimals.");
  const r = await request("search", data);
  accounts = r.accounts;
  cats = r.categories;
  const aid = $("account").value;
  $("account").replaceChildren(
    new Option("All accounts", ""),
    ...Object.entries(accounts).map(([k, v]) => new Option(v, k)),
  );
  $("account").value = aid;
  const box = $("matches");
  box.replaceChildren();
  for (const x of r.matches) {
    const b = button(
      x.merchant +
        " · " +
        money(x.amount) +
        "\n" +
        x.accountName +
        " · " +
        x.date,
      () => {
        choose(x);
        if (draft) $("editor").scrollIntoView();
      },
    );
    b.dataset.id = x.id;
    box.append(b);
  }
  if (!r.matches.length)
    box.append(
      el(
        "p",
        "No eligible cleared purchases. Check the date, amount and merchant.",
      ),
    );
  const first = r.matches[0];
  choose(
    automatic &&
      first?.exact &&
      first.score >= 80 &&
      (!r.matches[1] || first.score - r.matches[1].score >= 10)
      ? first
      : null,
  );
  if (draft) render();
}
$("search").onclick = () => run(() => search());
function blank() {
  return {
    name: "",
    cents: 0,
    category: "",
    taxable: true,
    confidence: "low",
    page: 1,
    universal: false,
  };
}
const overrides = new WeakSet();
const learningControls = new WeakMap();
const categoryOverrides = new WeakSet();
const autoCategories = new WeakSet();
const suggestions = new WeakMap();
function learningKey(item) {
  const normalized = (name) =>
    name
      .toUpperCase()
      .replace(/[^A-Z0-9]+/g, " ")
      .trim();
  const name = normalized(item.name);
  const same = draft.items
    .filter((i) => normalized(i.name) === name)
    .map((i) => i.category);
  return JSON.stringify([
    draft.merchant,
    item.name,
    item.category,
    item.cents > 0,
    same,
  ]);
}
function updateLearning(item) {
  const { check, hint } = learningControls.get(item);
  const suggestion = suggestions.get(item);
  if (overrides.has(item)) {
    hint.textContent = item.universal
      ? "Your choice · Across stores"
      : "Your choice · This store only";
  } else if (suggestion && suggestion.key === learningKey(item)) {
    item.universal = suggestion.enabled;
    hint.textContent =
      (item.universal ? "Suggested on · " : "Suggested off · ") +
      suggestion.reason;
  } else {
    item.universal = false;
    hint.textContent = "This store only until a suggestion is available.";
  }
  check.checked = item.universal;
}
function applyLearning(choices) {
  if (!choices || choices.length !== draft.items.length) return;
  draft.items.forEach((item, n) => {
    suggestions.set(item, { ...choices[n], key: learningKey(item) });
    updateLearning(item);
  });
}
function edit(data) {
  draft = data;
  for (const item of draft.items) item.taxable ??= true;
  for (const id of ["merchant", "date", "number"]) $(id).value = draft[id];
  draft.date = $("date").value;
  $("subtotal").value = draft.subtotal == null ? "" : dollars(draft.subtotal);
  $("receiptDetails").open = false;
  $("adjustmentPanel").open = false;
  if (selected && !draft.merchant.trim())
    $("merchant").value = draft.merchant = selected.merchant;
  $("total").value = draft.total ? dollars(draft.total) : "";
  $("editor").hidden = false;
  render();
}
$("manual").onclick = () => {
  if (draft && !confirm("Discard current item edits?")) return;
  clearDraft();
  edit({
    merchant: selected?.merchant || "",
    date: "",
    number: "",
    currency: "USD",
    total: selected?.amount || 0,
    items: [blank()],
    adjustments: [],
  });
  $("editor").scrollIntoView();
};
function formatTotals(lines) {
  const box = el("div", "", "totals");
  for (const line of lines) {
    const row = el("div", "", "pair");
    row.append(
      el("span", cats[line.category] || "Unknown category"),
      el("strong", money(-line.amount)),
    );
    box.append(row);
    if (line.notes) box.append(el("p", line.notes));
  }
  return box;
}
$("extract").onclick = () =>
  run(async () => {
    if (!$("consent").checked)
      throw Error("Review the prepared pages and confirm before sending.");
    if (draft && !confirm("Replace current edits with a new extraction?"))
      return;
    const payload = { pages: pages(), recheck: true };
    clearDraft();
    let r = await request("extract", payload);
    if (r.duplicate) {
      if (selected?.id !== r.duplicate) choose(null);
      $("selected").replaceChildren(
        el("strong", "Previously reviewed"),
        formatTotals(r.previous),
      );
      $("match").scrollIntoView();
      if (selected?.id !== r.duplicate)
        throw Error("Choose the original transaction to revise this receipt.");
      choose(selected);
      if (
        !confirm(
          "This receipt was already processed. Re-extract to revise the simulation?",
        )
      )
        return;
      r = await request("extract", { ...payload, revise: r.duplicate });
      if (r.duplicate) {
        choose(null);
        throw Error("The original purchase changed. Check the match again.");
      }
    }
    image = r.fingerprint;
    showOverlaps(r.overlap);
    edit(r.draft);
    applyLearning(r.learning);
    if (!selected) await search(true);
    $("match").scrollIntoView();
  }, "Reading receipt pages…");
function field(value, change, amount = false) {
  const x = el("input");
  x.maxLength = 160;
  if (amount) {
    x.inputMode = "decimal";
    x.value = value ? dollars(value) : "";
  } else x.value = value;
  x.oninput = () => {
    change(amount ? cents(x.value) : x.value);
    balance();
  };
  return x;
}
const kinds = {
  discount: "Discount",
  tax: "Sales tax",
  tip: "Tip",
  fee: "Fee",
  membership: "Membership",
  payment: "Other payment",
  other: "Other adjustment",
};
const line = (title, value) => {
  const row = el("div", "", "pair");
  row.append(
    el("span", title),
    el("strong", Number.isFinite(value) ? money(value) : "—"),
  );
  return row;
};

function showItemTotals(details = []) {
  $("items").setAttribute("aria-busy", "false");
  for (const n of draft.items.keys()) {
    const box = $("items").children[n].children[1];
    const detail = details[n];
    box.replaceChildren();
    if (!detail) continue;
    const rows = [line("Price", detail.price)];
    for (const [kind, amount] of Object.entries(detail.adjustments)) {
      if (amount || kind === "tax")
        rows.push(
          line(
            kind === "tax" && detail.estimated
              ? "Tax (estimated share)"
              : kinds[kind],
            amount,
          ),
        );
    }
    rows.push(line("Item total", detail.total));
    box.append(...rows);
  }
}
function render() {
  $("items").replaceChildren();
  draft.items.forEach((i, n) => {
    const box = el("div", "", "entry"),
      grid = el("div", "", "grid");
    grid.append(
      label(
        "Item " + (n + 1),
        field(i.name, (v) => {
          i.name = v;
        }),
      ),
      label(
        "Amount ($)",
        field(i.cents, (v) => (i.cents = v), true),
      ),
    );
    const category = label(
      i.category
        ? i.confidence === "medium"
          ? "Check suggestion"
          : "Category"
        : "Select category",
      select(options(cats, "Choose…"), i.category, (v) => {
        categoryOverrides.add(i);
        autoCategories.delete(i);
        i.category = v;
        i.confidence = v ? "high" : "low";
        render();
      }),
    );
    if (i.confidence !== "high") category.className = "checkme";
    const tax = label(
      "Include in sales tax",
      select(
        { yes: "Yes", no: "No" },
        i.taxable === false ? "no" : "yes",
        (v) => {
          i.taxable = v === "yes";
          balance();
        },
      ),
    );
    tax.className = "tax-option";
    grid.append(category);
    const settings = el("details");
    settings.append(el("summary", "Tax and learning options"), tax);
    if (i.quantity != null || i.unit_cents != null) {
      const qty = field(
        i.quantity ?? "",
        (v) => (i.quantity = v.trim() ? Number(v) : null),
      );
      qty.inputMode = "decimal";
      grid.append(
        label("Quantity or weight", qty),
        label(
          "Unit price ($)",
          field(i.unit_cents, (v) => (i.unit_cents = v === 0 ? null : v), true),
        ),
      );
    }
    const check = el("input");
    check.type = "checkbox";
    const hint = el("p", "", "learning-hint");
    hint.id = "learning-" + n;
    check.setAttribute("aria-describedby", hint.id);
    const scope = label("Learn across merchants ", check);
    scope.className = "check";
    learningControls.set(i, { check, hint, category });
    check.onchange = () => {
      overrides.add(i);
      i.universal = check.checked;
      updateLearning(i);
      invalidate();
    };
    settings.append(scope, hint);
    box.append(
      grid,
      el("div", "", "item-breakdown"),
      settings,
      button("Remove item", () => {
        draft.items.splice(n, 1);
        for (const a of draft.adjustments) {
          if (a.item === n) a.item = null;
          else if (a.item > n) a.item--;
        }
        render();
      }),
    );
    $("items").append(box);
  });
  $("adjustments").replaceChildren();
  draft.adjustments.forEach((a, n) => {
    const box = el("div", "", "entry"),
      grid = el("div", "", "grid");
    grid.append(
      label(
        "Adjustment",
        select(kinds, a.kind, (v) => {
          a.kind = v;
          a.rate = null;
          a.tax_code = null;
          render();
        }),
      ),
      label(
        "Amount ($)",
        field(a.cents, (v) => (a.cents = v), true),
      ),
    );
    const choices = {
      "":
        a.kind === "tax"
          ? a.rate
            ? "Automatic · " + a.rate + "%"
            : "Automatic"
          : "Proportional",
    };
    draft.items.forEach(
      (i, k) => (choices["i" + k] = "Item " + (k + 1) + " · " + i.name),
    );
    for (const [k, v] of Object.entries(cats))
      choices["c" + k] = "Category · " + v;
    box.append(
      grid,
      label(
        "Allocate to",
        select(
          choices,
          a.category ? "c" + a.category : a.item === null ? "" : "i" + a.item,
          (v) => {
            a.category = v.startsWith("c") ? v.slice(1) : "";
            a.item = v.startsWith("i") ? Number(v.slice(1)) : null;
            balance();
          },
        ),
      ),
      button("Remove adjustment", () => {
        draft.adjustments.splice(n, 1);
        render();
      }),
    );
    $("adjustments").append(box);
  });
  balance();
}
$("add").onclick = () => {
  draft.items.push(blank());
  render();
  $("items").lastChild.querySelector("input").focus();
};
$("adjust").onclick = () => {
  draft.adjustments.push({ kind: "tax", cents: 0, item: null, category: "" });
  render();
};
for (const id of ["merchant", "number", "date", "total"])
  $(id).oninput = () => {
    draft[id] = id === "total" ? cents($(id).value) : $(id).value;
    balance(id === "total");
  };
$("subtotal").oninput = () => {
  draft.subtotal = $("subtotal").value.trim()
    ? cents($("subtotal").value)
    : null;
  balance();
};
$("notes").onchange = () => balance(false);
let delay,
  sequence = 0;
function balance(reset = true) {
  invalidate();
  clearTimeout(delay);
  sequence++;
  if (reset) {
    $("overlapChecked").checked = false;
  }
  $("date").value = draft.date || selected?.date || "";
  $("dateHint").textContent = draft.date
    ? "Using the receipt date. Clear it to use the transaction date."
    : selected
      ? "Using the selected transaction date."
      : "Defaults to the transaction date once matched.";
  draft.items.forEach(updateLearning);
  $("adjustmentTitle").textContent = draft.adjustments.length
    ? "Taxes and adjustments · " +
      money(draft.adjustments.reduce((sum, a) => sum + a.cents, 0))
    : "Add tax, discount or other adjustment";
  $("items").className = draft.adjustments.some(
    (a) => a.kind === "tax" && a.item === null && !a.category,
  )
    ? "with-tax"
    : "";
  const missing = draft.items.findIndex(
    (i) => !cats[i.category] || !i.name.trim() || !i.cents,
  );
  const invalidAdjustment = draft.adjustments.findIndex(
    (a) =>
      !a.cents ||
      (["payment", "discount"].includes(a.kind) && a.cents > 0) ||
      (["membership", "other"].includes(a.kind) &&
        !a.category &&
        a.item === null),
  );
  const total = [...draft.items, ...draft.adjustments].reduce(
    (v, i) => v + i.cents,
    0,
  );
  const paid =
    draft.total +
    draft.adjustments
      .filter((a) => a.kind === "payment")
      .reduce((v, a) => v + a.cents, 0);
  const amount = selected?.amount;
  const gap = amount - paid;
  const box = $("difference");
  box.replaceChildren(
    line("Receipt total", draft.total),
    line("Allocated", total),
    line("Posted charge", amount),
  );
  if (paid !== draft.total) box.append(line("After other payments", paid));
  if (total !== paid) box.append(line("Receipt difference", paid - total));
  if (selected) box.append(line("Difference", amount - total));
  if (
    selected &&
    gap > 0 &&
    gap <= draft.total * 0.35 &&
    total === paid &&
    !draft.adjustments.some((a) => a.kind === "tip") &&
    draft.items.some((i) =>
      /restaurant|dining|cafe|takeout/i.test(cats[i.category]),
    )
  ) {
    box.append(
      button("Add possible tip " + money(gap), () => {
        draft.adjustments.push({
          kind: "tip",
          item: null,
          category: draft.items.find((i) =>
            /restaurant|dining|cafe|takeout/i.test(cats[i.category]),
          ).category,
          cents: gap,
        });
        draft.total += gap;
        $("total").value = dollars(draft.total);
        render();
      }),
    );
  }
  function updatePreview(checks = []) {
    const box = $("blockers");
    const issues = [];
    function issue(message, target) {
      issues.push(
        button(message, () => {
          if (target === "subtotal") $("receiptDetails").open = true;
          if (target === "match") $("filters").open = true;
          const field = typeof target === "string" ? $(target) : target;
          field.scrollIntoView({ block: "center" });
          field.focus({ preventScroll: true });
        }),
      );
    }
    if (!selected) issue("Select a posted transaction", "match");
    if (!draft.merchant.trim()) issue("Enter the merchant", "merchant");

    if (!(draft.total > 0)) issue("Enter a valid receipt total", "total");
    if (!draft.items.length) issue("Add at least one item", "add");
    if (missing >= 0) {
      const i = draft.items[missing];
      const label = !i.name.trim()
        ? "Enter a name"
        : !i.cents
          ? "Check the amount"
          : "Choose a category";
      issue(label + " for item " + (missing + 1), $("items").children[missing]);
    }
    if (invalidAdjustment >= 0) {
      $("adjustmentPanel").open = true;
      const a = draft.adjustments[invalidAdjustment];
      const label = !a.cents
        ? "Enter a nonzero amount"
        : a.kind === "discount" || a.kind === "payment"
          ? "Enter a negative amount"
          : "Choose an item or category";
      issue(
        label + " for adjustment " + (invalidAdjustment + 1),
        $("adjustments").children[invalidAdjustment],
      );
    }
    for (const check of checks)
      issue(
        check.message,
        check.item == null
          ? "subtotal"
          : $("items").children[check.item].children[0].children[1].children[0],
      );
    if (
      Number.isFinite(total) &&
      total !== paid &&
      draft.total > 0 &&
      Number.isFinite(paid)
    )
      issue(
        "Items and adjustments are " +
          money(Math.abs(total - paid)) +
          (total < paid ? " short" : " over") +
          ". Check the item prices.",
        "difference",
      );
    if (selected && paid !== amount && Number.isFinite(paid))
      issue("Match the receipt after payments to the posted charge", "total");
    if (!$("verifyOverlap").hidden && !$("overlapChecked").checked)
      issue(
        "Check the repeated items and confirm below the totals",
        "overlapChecked",
      );
    draft.items.forEach((i, n) => {
      if (
        (i.quantity != null &&
          (!Number.isFinite(i.quantity) ||
            i.quantity <= 0 ||
            i.quantity > 1000000)) ||
        !Number.isFinite(i.unit_cents ?? 0)
      )
        issue(
          "Check quantity and unit price for item " + (n + 1),
          $("items").children[n],
        );
    });
    if (!Number.isFinite(draft.subtotal ?? 0))
      issue("Check the printed subtotal", "subtotal");
    const attention = $("attention");
    attention.hidden = !issues.length;
    attention.replaceChildren();
    if (issues.length)
      attention.append(
        button(issues[0].textContent, () => issues[0].onclick()),
      );
    box.hidden = !issues.length;
    box.replaceChildren(el("strong", "Before you can review"), ...issues);
    $("preview").disabled = !!issues.length;
    if (!issues.length && selected && image) {
      attention.hidden = false;
      attention.append(
        button("Review category totals", () => $("preview").click()),
      );
    }
  }
  updatePreview();
  $("balance").replaceChildren();
  if (
    draft.items.every((item) => item.cents) &&
    invalidAdjustment < 0 &&
    draft.items.length &&
    Number.isFinite(draft.total)
  ) {
    const current = sequence;
    $("items").setAttribute("aria-busy", "true");
    delay = setTimeout(async () => {
      try {
        const r = await request("totals", draft);
        if (sequence === current) {
          if (!busy && !proof && r.learning) {
            let changed = false;
            draft.items.forEach((item, n) => {
              if (
                categoryOverrides.has(item) ||
                (item.category && !autoCategories.has(item))
              )
                return;
              const key = r.learning[n]?.category;
              const value = key && cats[key] ? key : "";
              if (item.category === value) return;
              item.category = value;
              item.confidence = value ? "medium" : "low";
              autoCategories.add(item);
              const label = learningControls.get(item).category;
              label.children[0].value = value;
              label.firstChild.textContent = value
                ? "Check suggestion"
                : "Select category";
              changed = true;
            });
            if (changed) {
              balance(false);
              return;
            }
            applyLearning(r.learning);
          }
          showOverlaps(r.overlap);
          updatePreview(r.issues);
          showItemTotals(r.breakdown);
          $("balance").hidden = true;
        }
      } catch (e) {
        if (sequence === current) {
          showItemTotals();
          $("balance").hidden = false;
          $("balance").textContent = e.message;
          $("preview").disabled = true;
          $("attention").hidden = false;
          $("attention").replaceChildren(
            button(e.message, () => $("balance").scrollIntoView()),
          );
        }
      }
    }, 250);
  } else showItemTotals();
}
$("overlapChecked").onchange = () => balance(false);
function proposal() {
  const { account, id, date, version } = selected;
  return {
    target: { account, id, date, version },
    draft: { ...draft, date: draft.date || selected.date },
    notes: $("notes").value,

    overlap_checked: $("overlapChecked").checked,
    fingerprint: image,
  };
}
$("preview").onclick = () =>
  run(async () => {
    const r = await request("preview", proposal());
    proof = r.proof;
    showItemTotals(r.breakdown);
    const names = {
      split: "Split by category",
      recategorize: "Change category",
      notes: "Update notes only",
      confirm: "Confirm category · no change",
    };
    $("summary").replaceChildren(el("p", $("selected").textContent));
    if (r.previous)
      $("summary").append(
        el("strong", "Previous simulation"),
        formatTotals(r.previous),
      );
    $("summary").append(
      el("strong", names[r.operation]),
      formatTotals(r.lines),
    );
    $("similarPurchase").hidden = !r.similar;
    $("distinctPurchase").checked = false;
    $("revise").hidden = !r.previous;
    $("revision").checked = false;
    $("final").hidden = false;
    $("final").scrollIntoView();
  });
$("approve").onclick = () =>
  run(async () => {
    if (!proof) throw Error("Review the latest proposal first.");
    await request("approve", {
      ...proposal(),
      proof,
      revision: $("revision").checked,
      distinct_purchase: $("distinctPurchase").checked,
    });
    end("Simulation saved. Your budget is unchanged.");
  }, "Verifying transaction…");
const token = location.hash.slice(1);
history.replaceState(null, "", "/receipts");
const message = sessionStorage.getItem("receiptStatus");
sessionStorage.removeItem("receiptStatus");
if (message) status(message);
if (token)
  run(async () => {
    const opened = await request("open", { token });
    session = opened.session;
    started = Date.now();
    touched = started;
    $("intro").hidden = true;
    $("workspace").hidden = false;
    timer = setInterval(clock, 1000);
    clock();
    await search();
  }, "Loading eligible purchases…");
window.addEventListener("pagehide", () => {
  if (session) {
    $("workspace").replaceChildren();
    session = "";
  }
});
window.addEventListener("pageshow", (e) => {
  if (e.persisted) location.reload();
});
