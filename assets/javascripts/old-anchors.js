/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

// The fault targets and fault models chapters were once single pages.
// mkdocs-redirects sends their old URLs to the chapter index and keeps the
// #fragment; this sends a fragment that named a section of the old page to
// the page that now holds that section.
(function () {
  var maps = {
    "manual/fault-targets/index.html": {
      "targets-and-backends": "#choosing-a-target",
      "registers": "registers.html",
      "memory": "memory.html",
      "one-variable": "memory.html#one-variable",
      "one-section": "memory.html#one-section",
      "address-range": "memory.html#address-range",
      "the-stack": "memory.html#the-stack",
      "access-size": "memory.html#how-hfim-applies-the-fault",
      "random-dram-byte": "memory.html#random-dram-word",
      "caches": "cache-data.html",
      "cache-ecc": "cache-ecc.html",
      "dram-and-nvm": "dram.html",
      "dram-error-models": "../fault-models/dram-error-models.html",
      "dram-ecc": "dram.html#dram-ecc",
      "nvm-endurance": "nvm-tags.html#nvm-endurance",
      "nvm-tag-store": "nvm-tags.html",
      "microarchitecture": "physical-registers.html",
      "coherence": "coherence.html"
    },
    "manual/fault-targets/memory.html": {
      "random-dram-byte": "#random-dram-word"
    },
    "manual/fault-models/index.html": {
      "which-bits-can-be-drawn": "../fault-targets/index.html#bits-that-can-flip",
      "single-bit-flip": "single-bit-flip.html",
      "stuck-at": "stuck-at.html",
      "multi-bit": "multi-bit.html",
      "persistent-faults": "stuck-at.html#applied-once-or-held",
      "combinations": "combined.html",
      "dram-error-models": "dram-error-models.html",
      "replaying-exact-faults": "../running-campaigns.html#replaying-exact-faults"
    }
  };
  var path = window.location.pathname;
  var hash = window.location.hash.slice(1);
  if (!hash) return;
  for (var page in maps) {
    if (path.slice(-page.length) === page && maps[page][hash]) {
      window.location.replace(maps[page][hash]);
      return;
    }
  }
})();
