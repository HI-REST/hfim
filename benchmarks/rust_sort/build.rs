/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

use std::path::PathBuf;
use std::env;

fn main() {
    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let target = env::var("TARGET").unwrap_or_default();

    // Pick arch-specific linker script from SDK
    let arch_dir = if target.contains("aarch64") {
        "aarch64"
    } else {
        "riscv64"
    };

    // Try multiple SDK layouts
    let linker_script = manifest_dir
        .join(format!("../../sdk/bare/{}/link.ld", arch_dir))
        .canonicalize()
        .or_else(|_| manifest_dir.join(format!("../../sdk/{}/link.ld", arch_dir)).canonicalize())
        .or_else(|_| manifest_dir.join("../../sdk/startup/linker.ld").canonicalize())
        .expect("Could not find SDK linker script");

    println!("cargo:rustc-link-arg=-T{}", linker_script.display());
    if target.contains("riscv") {
        println!("cargo:rustc-link-arg=--no-relax");
    }
    println!("cargo:rerun-if-changed={}", linker_script.display());
}
