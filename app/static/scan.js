// IMEI / serial barcode scanner with back and front camera
(function () {
  const zxingUrl = document.currentScript.dataset.zxing;
  let session = null;

  function luhn(text) {
    let sum = 0;
    for (let i = 0; i < text.length; i++) {
      let digit = Number(text[text.length - 1 - i]);
      if (i % 2) digit = digit * 2 > 9 ? digit * 2 - 9 : digit * 2;
      sum += digit;
    }
    return sum % 10 === 0;
  }

  // a phone box has several barcodes: for IMEI only accept a real 15 digit IMEI
  function accept(raw, imei) {
    const text = String(raw || "").trim();
    if (!imei) return text.length >= 4 && text.length <= 40 ? text : "";
    const digits = text.replace(/\D/g, "");
    return digits.length === 15 && luhn(digits) ? digits : "";
  }

  function loadZxing() {
    if (window.ZXing) return Promise.resolve();
    return new Promise((done, fail) => {
      const script = document.createElement("script");
      script.src = zxingUrl;
      script.onload = done;
      script.onerror = fail;
      document.head.appendChild(script);
    });
  }

  // returns a function: canvas -> text or ""
  async function makeReader() {
    if (window.BarcodeDetector) {
      try {
        const detector = new BarcodeDetector();
        await detector.detect(document.createElement("canvas")).catch(() => {});
        const formats = await BarcodeDetector.getSupportedFormats();
        if (formats.includes("code_128")) {
          return async (canvas) => (await detector.detect(canvas)).map((c) => c.rawValue);
        }
      } catch (e) {}
    }
    await loadZxing();
    const reader = new ZXing.MultiFormatReader();
    reader.setHints(new Map([[ZXing.DecodeHintType.TRY_HARDER, true]]));
    return async (canvas) => {
      const source = new ZXing.HTMLCanvasElementLuminanceSource(canvas);
      try {
        return [reader.decodeWithState(new ZXing.BinaryBitmap(new ZXing.HybridBinarizer(source))).getText()];
      } catch (e) {
        return [];
      }
    };
  }

  function draw(canvas, source, width, height, band) {
    const scale = Math.min(1, 1280 / width);
    const top = band ? height * (0.5 - band / 2) : 0;
    const part = band ? height * band : height;
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(part * scale);
    canvas.getContext("2d", { willReadFrequently: true })
      .drawImage(source, 0, top, width, part, 0, 0, canvas.width, canvas.height);
  }

  function stop() {
    if (!session) return;
    clearTimeout(session.timer);
    if (session.stream) session.stream.getTracks().forEach((t) => t.stop());
    session.box.remove();
    session = null;
  }
  window.stopScanner = stop;

  function found(current, value) {
    current.input.value = value;
    current.input.dispatchEvent(new Event("input", { bubbles: true }));
    if (navigator.vibrate) navigator.vibrate(80);
    stop();
  }

  async function startCamera(current) {
    if (current.stream) current.stream.getTracks().forEach((t) => t.stop());
    current.stream = null;
    if (!window.isSecureContext || !navigator.mediaDevices) {
      current.say("Live camera works only on an https:// address. Use 'Take photo' instead.");
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: current.facing }, width: { ideal: 1920 }, height: { ideal: 1080 } },
        audio: false,
      });
      if (session !== current) return stream.getTracks().forEach((t) => t.stop());
      current.stream = stream;
      current.video.srcObject = stream;
      await current.video.play().catch(() => {});
      current.say((current.facing === "environment" ? "Back" : "Front") + " camera. Hold the barcode on the line.");
    } catch (e) {
      current.say("Camera not allowed or not found. Allow camera access, or use 'Take photo'.");
    }
  }

  async function loop(current) {
    if (session !== current) return;
    const video = current.video;
    if (current.stream && video.videoWidth) {
      current.turn = !current.turn;
      draw(current.canvas, video, video.videoWidth, video.videoHeight, current.turn ? 0.35 : 0);
      for (const raw of await current.read(current.canvas).catch(() => [])) {
        const value = accept(raw, current.imei);
        if (value && session === current) return found(current, value);
      }
    }
    current.timer = setTimeout(() => loop(current), 180);
  }

  async function open(button) {
    stop();
    const input = button.closest(".scan-field").querySelector("input");
    const box = document.createElement("div");
    box.className = "scanner";
    box.innerHTML = '<div><div class="view"><video playsinline muted></video></div><p></p>' +
      '<div class="dialog-buttons"><button type="button" data-switch>Switch camera</button>' +
      '<label class="btn">Take photo<input type="file" accept="image/*" capture="environment" hidden></label>' +
      '<button type="button" data-stop>Close</button></div></div>';
    document.body.appendChild(box);
    const current = (session = {
      box, input, imei: "imei" in button.dataset, facing: "environment",
      video: box.querySelector("video"), canvas: document.createElement("canvas"),
      say: (text) => (box.querySelector("p").textContent = text),
    });
    box.querySelector("[data-stop]").onclick = stop;
    box.querySelector("[data-switch]").onclick = () => {
      current.facing = current.facing === "environment" ? "user" : "environment";
      startCamera(current);
    };
    box.querySelector("input[type=file]").onchange = async (event) => {
      event.stopPropagation();
      const file = event.target.files[0];
      if (!file || !current.read) return;
      current.say("Reading photo…");
      const image = await createImageBitmap(file);
      for (const band of [0, 0.5, 0.25]) {
        draw(current.canvas, image, image.width, image.height, band);
        for (const raw of await current.read(current.canvas).catch(() => [])) {
          const value = accept(raw, current.imei);
          if (value) return found(current, value);
        }
      }
      current.say("No " + (current.imei ? "IMEI" : "barcode") + " found. Take a closer, sharper photo.");
      event.target.value = "";
    };
    current.say("Starting camera…");
    try {
      current.read = await makeReader();
    } catch (e) {
      return current.say("Scanner could not load. Type the number instead.");
    }
    if (session !== current) return;
    await startCamera(current);
    loop(current);
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-scan]");
    if (button) {
      event.preventDefault();
      open(button);
    }
  });
  addEventListener("pagehide", stop);
})();
