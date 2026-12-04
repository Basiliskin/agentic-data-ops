(function () {
  "use strict";

  var CHAR_MS = 28;
  var MAX_TYPE_MS = 2200;

  function setUp(box) {
    var screen = box.querySelector(".replay-screen");
    var controls = box.querySelector(".replay-controls");
    var pauseButton = box.querySelector("[data-replay-pause]");
    var restartButton = box.querySelector("[data-replay-restart]");
    var lines = Array.prototype.map.call(screen.querySelectorAll(".line"), function (span) {
      return { node: span, text: span.textContent, at: parseFloat(span.dataset.t) * 1000 };
    });
    if (!lines.length || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      screen.scrollTop = screen.scrollHeight;
      return;
    }

    var index = 0;
    var clock = 0;
    var timer = null;
    var paused = false;

    function scrollDown() {
      screen.scrollTop = screen.scrollHeight;
    }

    function typeCommand(line, next) {
      var gap = (lines[index + 1] ? lines[index + 1].at : line.at + MAX_TYPE_MS) - line.at;
      var step = Math.max(8, Math.min(CHAR_MS, (Math.min(gap, MAX_TYPE_MS) - 200) / line.text.length));
      var shown = 0;
      line.node.textContent = "";
      line.node.classList.add("typing");
      function tick() {
        shown += 1;
        line.node.textContent = line.text.slice(0, shown);
        clock += step;
        if (shown < line.text.length) {
          schedule(tick, step);
        } else {
          line.node.classList.remove("typing");
          next();
        }
      }
      schedule(tick, step);
    }

    function show() {
      if (index >= lines.length) {
        pauseButton.disabled = true;
        return;
      }
      var line = lines[index];
      screen.appendChild(line.node);
      screen.appendChild(document.createTextNode("\n"));
      scrollDown();
      var advance = function () {
        index += 1;
        waitForNext();
      };
      if (line.node.classList.contains("cmd")) {
        typeCommand(line, advance);
      } else {
        advance();
      }
    }

    function waitForNext() {
      if (index >= lines.length) {
        show();
        return;
      }
      var delay = Math.max(0, lines[index].at - clock);
      clock += delay;
      schedule(show, delay);
    }

    var pending = null;
    function schedule(fn, delay) {
      pending = fn;
      timer = window.setTimeout(function () {
        pending = null;
        fn();
      }, delay);
    }

    function setPaused(value) {
      paused = value;
      pauseButton.textContent = paused ? "Resume" : "Pause";
      pauseButton.setAttribute(
        "aria-label",
        paused ? "Resume the terminal replay" : "Pause the terminal replay"
      );
    }

    pauseButton.addEventListener("click", function () {
      if (paused) {
        setPaused(false);
        if (pending) {
          schedule(pending, 0);
        }
      } else {
        setPaused(true);
        window.clearTimeout(timer);
      }
    });

    function start() {
      window.clearTimeout(timer);
      pending = null;
      index = 0;
      clock = 0;
      setPaused(false);
      pauseButton.disabled = false;
      lines.forEach(function (line) {
        line.node.textContent = line.text;
        line.node.classList.remove("typing");
      });
      screen.textContent = "";
      waitForNext();
    }

    restartButton.addEventListener("click", start);
    controls.hidden = false;
    start();
  }

  Array.prototype.forEach.call(document.querySelectorAll("[data-replay]"), setUp);
})();
