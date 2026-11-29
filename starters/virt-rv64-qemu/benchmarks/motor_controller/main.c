/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

#include "hfim.h"
#include "uart.h"

enum { TICKS = 32, HELLO = 'H', READY = 'R', SAMPLE = 'S', DRIVE = 'D',
       END = 'E', DONE = 'F', ACK = 'A', STOP = 255 };

volatile uint32_t drive_history[TICKS];
volatile uint32_t completed_ticks;

static unsigned receive(void)
{
    unsigned byte = uart_read();
    if (byte == STOP)
        fim_exit(FIM_EXIT_FAILURE);
    return byte;
}

static void expect(unsigned byte)
{
    if (receive() != byte)
        fim_exit(FIM_EXIT_FAILURE);
}

int main(void)
{
    fim_init();
    expect(HELLO);
    uart_enable_fifo();
    uart_write(READY);
    for (unsigned tick = 0; tick < TICKS; ++tick) {
        expect(SAMPLE);
        expect(tick);
        unsigned speed = receive();
        if (speed > 100)
            fim_exit(FIM_EXIT_FAILURE);

        // Integral speed control. Setpoints and drive use a 0..100 scale.
        int target = tick < TICKS / 2 ? 60 : 30;
        uint32_t previous = tick ? drive_history[tick - 1] : 0;
        fim_breakpoint();
        int64_t drive = (int64_t)previous + (target - (int)speed) / 2;
        if (drive < 0) drive = 0;
        if (drive > 100) drive = 100;
        drive_history[tick] = drive;
        completed_ticks = tick + 1;
        uart_write(DRIVE);
        uart_write(tick);
        uart_write((uint8_t)drive);
    }
    expect(END);
    uart_write(DONE);
    expect(ACK);
    fim_exit(0);
}
