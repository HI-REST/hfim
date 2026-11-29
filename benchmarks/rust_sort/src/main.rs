/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

//! rust_sort - minimal baremetal benchmark for FIM E2E testing.
//!
//! Supports RISC-V and AArch64. Self-contained: provides _start, BSS clear,
//! stack setup, fim_init/fim_exit, and insertion sort over a static array.

#![no_std]
#![no_main]
#![allow(static_mut_refs)]

use core::panic::PanicInfo;

// ---------------------------------------------------------------------------
// MMIO constants (QEMU virt machine)
// ---------------------------------------------------------------------------
const UART_TX: *mut u8 = {
    #[cfg(target_arch = "riscv64")]
    { 0x10000000usize as *mut u8 }
    #[cfg(target_arch = "aarch64")]
    { 0x09000000usize as *mut u8 }  // PL011 UART on aarch64 virt
};

// ---------------------------------------------------------------------------
// Stack (placed in .bss so the linker sees it)
// ---------------------------------------------------------------------------
const STACK_SIZE: usize = 8192;

#[link_section = ".bss"]
static mut STACK: [u8; STACK_SIZE] = [0u8; STACK_SIZE];

// ---------------------------------------------------------------------------
// Array under test - zero-initialised → lives in .bss
// ---------------------------------------------------------------------------
const N: usize = 128;

#[link_section = ".bss"]
static mut ARRAY: [i32; N] = [0i32; N];

// ---------------------------------------------------------------------------
// _start: arch-specific startup
// ---------------------------------------------------------------------------
#[cfg(target_arch = "riscv64")]
core::arch::global_asm!(
    ".section .text.start",
    ".global _start",
    "_start:",
    "   la   t0, __bss_start",
    "   la   t1, __bss_end",
    "1: bge  t0, t1, 2f",
    "   sw   zero, 0(t0)",
    "   addi t0, t0, 4",
    "   j    1b",
    "2:",
    "   la   sp, {stack}",
    "   li   t0, {stack_size}",
    "   add  sp, sp, t0",
    "   call rust_main",
    "   j    .",
    stack = sym STACK,
    stack_size = const STACK_SIZE,
);

#[cfg(target_arch = "aarch64")]
core::arch::global_asm!(
    ".section .text.start",
    ".global _start",
    "_start:",
    // Zero BSS
    "   adrp x0, __bss_start",
    "   add  x0, x0, :lo12:__bss_start",
    "   adrp x1, __bss_end",
    "   add  x1, x1, :lo12:__bss_end",
    "1: cmp  x0, x1",
    "   b.ge 2f",
    "   str  wzr, [x0], #4",
    "   b    1b",
    "2:",
    // Set stack
    "   adrp x0, {stack}",
    "   add  x0, x0, :lo12:{stack}",
    "   mov  x1, {stack_size}",
    "   add  sp, x0, x1",
    // Call main
    "   bl   rust_main",
    "   b    .",
    stack = sym STACK,
    stack_size = const STACK_SIZE,
);

// ---------------------------------------------------------------------------
// FIM instrumentation markers
// ---------------------------------------------------------------------------

#[no_mangle]
#[inline(never)]
pub extern "C" fn fim_init() {
    unsafe {
        core::arch::asm!("", options(nomem, nostack, preserves_flags));
    }
}

#[no_mangle]
#[inline(never)]
pub extern "C" fn fim_exit(code: i32) -> ! {
    if code == 0 {
        uart_puts("PASS\n");
    } else {
        uart_puts("FAIL\n");
    }
    exit_qemu(code);
}

// ---------------------------------------------------------------------------
// Benchmark
// ---------------------------------------------------------------------------

fn init_array(arr: &mut [i32; N]) {
    for (i, v) in arr.iter_mut().enumerate() {
        *v = (N as i32) - (i as i32);
    }
}

fn insertion_sort(arr: &mut [i32; N]) {
    for i in 1..N {
        let key = arr[i];
        let mut j = i;
        while j > 0 && arr[j - 1] > key {
            arr[j] = arr[j - 1];
            j -= 1;
        }
        arr[j] = key;
    }
}

fn verify(arr: &[i32; N]) -> bool {
    for (i, &v) in arr.iter().enumerate() {
        if v != (i as i32 + 1) {
            return false;
        }
    }
    true
}

#[no_mangle]
pub extern "C" fn rust_main() -> ! {
    unsafe {
        init_array(&mut ARRAY);
        fim_init();
        insertion_sort(&mut ARRAY);
        let ok = verify(&ARRAY);
        fim_exit(if ok { 0 } else { 1 });
    }
}

// ---------------------------------------------------------------------------
// Panic handler
// ---------------------------------------------------------------------------

#[panic_handler]
fn panic(_: &PanicInfo) -> ! {
    uart_puts("PANIC\n");
    exit_qemu(1);
}

// ---------------------------------------------------------------------------
// MMIO helpers
// ---------------------------------------------------------------------------

fn uart_puts(s: &str) {
    for b in s.bytes() {
        unsafe { UART_TX.write_volatile(b); }
    }
}

#[cfg(target_arch = "riscv64")]
fn exit_qemu(code: i32) -> ! {
    const SIFIVE_TEST: *mut u32 = 0x100000usize as *mut u32;
    let val = if code == 0 { 0x5555u32 } else { 0x3333u32 | ((code as u32) << 16) };
    unsafe { SIFIVE_TEST.write_volatile(val); }
    loop { unsafe { core::arch::asm!("wfi", options(nomem, nostack)); } }
}

#[cfg(target_arch = "aarch64")]
fn exit_qemu(code: i32) -> ! {
    // PSCI SYSTEM_OFF via HVC
    let _ = code;
    unsafe {
        core::arch::asm!(
            "ldr x0, =0x84000008",
            "hvc #0",
            options(noreturn)
        );
    }
}
