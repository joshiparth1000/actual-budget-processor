// Rasterize locally. Only re-encoded JPEG pixels can reach the extraction API.
const canvas = (w, h) =>
  Object.assign(document.createElement("canvas"), {
    width: Math.max(1, Math.round(w)),
    height: Math.max(1, Math.round(h)),
  });
function flatten(src, x = 0, y = 0, w = src.width, h = src.height) {
  const c = canvas(w, h),
    ctx = c.getContext("2d");
  ctx.fillStyle = "white";
  ctx.fillRect(0, 0, c.width, c.height);
  ctx.drawImage(src, x, y, w, h, 0, 0, c.width, c.height);
  return c;
}
async function decode(file, remaining) {
  if (file.size > 20 * 1024 * 1024) throw Error("Choose files under 20 MB.");
  if (file.type === "application/pdf" || /\.pdf$/i.test(file.name)) {
    const pdf = await import("/receipts/pdf.mjs");
    pdf.GlobalWorkerOptions.workerSrc = "/receipts/worker.mjs";
    const task = pdf.getDocument({
      data: await file.arrayBuffer(),
      isEvalSupported: false,
      enableXfa: false,
      useWasm: false,
      disableFontFace: true,
      maxImageSize: 24000000,
    });
    const out = [];
    try {
      const doc = await task.promise;
      if (doc.numPages > remaining)
        throw Error("Use at most five pages per receipt.");
      for (let n = 1; n <= doc.numPages; n++) {
        const p = await doc.getPage(n),
          v = p.getViewport({ scale: 1 });
        const viewport = p.getViewport({
          scale: 1600 / Math.max(v.width, v.height),
        });
        const c = canvas(viewport.width, viewport.height);
        await p.render({
          canvasContext: c.getContext("2d"),
          canvas: c,
          viewport,
        }).promise;
        out.push(c);
        p.cleanup();
      }
    } finally {
      await task.destroy();
    }
    return out;
  }
  if (/\.hei[cf]$/i.test(file.name) || /^image\/hei[cf]/.test(file.type)) {
    const { heicTo } = await import("/receipts/heic.mjs");
    file = await heicTo({ blob: file, type: "image/jpeg", quality: 0.96 });
  }
  if (!["image/jpeg", "image/png", "image/webp"].includes(file.type))
    throw Error("Choose a JPG, PNG, HEIC or PDF.");
  const img = await createImageBitmap(file);
  const scale = Math.min(1, 1600 / Math.max(img.width, img.height));
  const c = canvas(img.width * scale, img.height * scale);
  const ctx = c.getContext("2d");
  ctx.fillStyle = "white";
  ctx.fillRect(0, 0, c.width, c.height);
  ctx.drawImage(img, 0, 0, c.width, c.height);
  img.close();
  return [c];
}

export function capture($, el, button, run, changed) {
  const pages = [];
  function render(modified = true) {
    if (modified) changed();
    $("consent").checked = false;
    $("send").hidden = !pages.length;
    $("pages").replaceChildren();
    pages.forEach(({ image, undo }, index) => {
      const box = el("div", "", "page"),
        tools = el("div", "", "row"),
        info = el("strong", "Page " + (index + 1)),
        c = flatten(image);
      box.append(info, c, tools);
      $("pages").append(box);
      let mode = "",
        start = null;
      function update(next, pending = "") {
        pages[index] = { image: next, undo: image, pending };
        render();
      }
      function move(step) {
        const other = index + step;
        if (other < 0 || other >= pages.length) return;
        pages.splice(other, 0, ...pages.splice(index, 1));
        render();
      }
      function select(tool) {
        $("consent").checked = false;
        pages[index].pending = tool;
        mode = tool;
        c.className = "draw";
        info.textContent = "Drag a rectangle to " + tool;
      }
      if (pages[index].pending) select(pages[index].pending);
      tools.append(
        button("Mask", () => select("mask")),
        button("Crop", () => select("crop")),
        button("Rotate", () => {
          const next = canvas(image.height, image.width),
            ctx = next.getContext("2d");
          ctx.translate(image.height, 0);
          ctx.rotate(Math.PI / 2);
          ctx.drawImage(image, 0, 0);
          update(next, mode);
        }),
      );
      if (undo) tools.append(button("Undo", () => update(undo, mode)));
      if (index) tools.append(button("Earlier", () => move(-1)));
      if (index < pages.length - 1)
        tools.append(button("Later", () => move(1)));
      tools.append(
        button("Remove", () => {
          pages.splice(index, 1);
          render();
        }),
      );
      function point(e) {
        const r = c.getBoundingClientRect();
        return [
          Math.max(
            0,
            Math.min(c.width, ((e.clientX - r.left) * c.width) / r.width),
          ),
          Math.max(
            0,
            Math.min(c.height, ((e.clientY - r.top) * c.height) / r.height),
          ),
        ];
      }
      function rect(e) {
        const [a, b] = point(e),
          [x, y] = start;
        return [
          Math.floor(Math.min(x, a)),
          Math.floor(Math.min(y, b)),
          Math.ceil(Math.abs(a - x)),
          Math.ceil(Math.abs(b - y)),
        ];
      }
      c.onpointerdown = (e) => {
        if (mode && !start) {
          c.setPointerCapture(e.pointerId);
          start = point(e);
          start.pointer = e.pointerId;
          $("consent").checked = false;
        }
      };
      c.onpointermove = (e) => {
        if (start?.pointer !== e.pointerId) return;
        const ctx = c.getContext("2d");
        ctx.drawImage(image, 0, 0);
        ctx.fillStyle = mode === "mask" ? "black" : "#00796766";
        ctx.fillRect(...rect(e));
      };
      c.onpointercancel = c.onlostpointercapture = (e) => {
        if (start?.pointer !== e.pointerId) return;
        start = null;
        render(false);
      };
      c.onpointerup = (e) => {
        if (start?.pointer !== e.pointerId) return;
        const r = rect(e);
        start = null;
        if (r[2] < 2 || r[3] < 2) {
          render(false);
          return;
        }
        if (mode === "crop") update(flatten(image, ...r));
        else {
          const next = flatten(image);
          next.getContext("2d").fillRect(...r);
          update(next);
        }
      };
    });
  }
  for (const [trigger, input] of [
    ["photo", "camera"],
    ["browse", "files"],
  ]) {
    $(trigger).onclick = () => $(input).click();
    $(input).onchange = () =>
      run(async () => {
        const files = [...$(input).files];
        $(input).value = "";
        for (const file of files) {
          if (pages.length >= 5) throw Error("Use up to five pages.");
          for (const image of await decode(file, 5 - pages.length))
            pages.push({ image });
          render();
        }
      }, "Preparing local preview…");
  }
  return () => {
    if (pages.some((p) => p.pending))
      throw Error(
        "Finish the mask or crop on each page, or remove the unfinished page.",
      );
    return pages.map(
      (p) => p.image.toDataURL("image/jpeg", 0.88).split(",")[1],
    );
  };
}
