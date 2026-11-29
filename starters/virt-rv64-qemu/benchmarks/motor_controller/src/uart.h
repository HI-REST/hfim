/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

#ifndef MOTOR_UART_H
#define MOTOR_UART_H
#include <stdint.h>

void uart_enable_fifo(void);
uint8_t uart_read(void);
void uart_write(uint8_t byte);
#endif
