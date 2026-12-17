# Bare-metal RV32I: sum a fixed array of 32 words and report via MMIO.
# Register roles (fixed on purpose so injections target known state):
#   a0 (x10) accumulator   t0 (x5) array pointer   t1 (x6) end pointer (loop bound)
#   t2 (x7)  loaded element   t3/t4 MMIO scratch   s11 (x27) never used
# MMIO: 0x10000000 <- result, 0x10000004 <- 0xC0FFEE (end marker)
    .section .text.start
    .globl _start
_start:
    la   t0, array
    la   t1, array_end
    li   a0, 0
loop:
    lw   t2, 0(t0)
    add  a0, a0, t2
    addi t0, t0, 4
    bne  t0, t1, loop
    li   t3, 0x10000000
    sw   a0, 0(t3)
    li   t4, 0xC0FFEE
    sw   t4, 4(t3)
1:  j    1b

    .section .data
    .align 2
array:
    .word 3, 1, 4, 1, 5, 9, 2, 6, 5, 3, 5, 8, 9, 7, 9, 3
    .word 2, 3, 8, 4, 6, 2, 6, 4, 3, 3, 8, 3, 2, 7, 9, 5
array_end:
