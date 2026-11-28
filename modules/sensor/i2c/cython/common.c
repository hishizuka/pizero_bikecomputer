#include "common.h"

#include <fcntl.h>
#include <linux/i2c-dev.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

#define I2C_DEVICE "/dev/i2c-1"

static int i2c_open(uint8_t addr) {
    int fd = open(I2C_DEVICE, O_RDWR);
    if (fd < 0) {
        perror("Failed to open the i2c bus");
        return -1;
    }
    
    if (ioctl(fd, I2C_SLAVE, addr) < 0) {
        perror("Failed to acquire bus access and/or talk to slave");
        close(fd);
        return -1;
    }

    return fd;
}

int8_t i2c_init_first(int *fd, const uint8_t *addresses, size_t count,
                      int8_t (*configure)(void)) {
    int8_t result = -1;
    for (size_t i = 0; i < count; i++) {
        *fd = i2c_open(addresses[i]);
        if (*fd < 0) continue;
        result = configure();
        if (result == 0) return 0;
        i2c_close_device(fd);
    }
    return result;
}

void i2c_close_device(int *fd) {
    if (*fd >= 0) {
        close(*fd);
        *fd = -1;
    }
}

int8_t i2c_read(uint8_t reg_addr, uint8_t *data, uint32_t len, void *intf_ptr) {
    int fd = *(int *)intf_ptr;
    if (write(fd, &reg_addr, 1) != 1) return -1;
    if (read(fd, data, len) != (ssize_t)len) return -1;
    return 0;
}

int8_t i2c_write(uint8_t reg_addr, const uint8_t *data, uint32_t len, void *intf_ptr) {
    int fd = *(int *)intf_ptr;
    uint8_t buffer[len + 1];
    buffer[0] = reg_addr;
    memcpy(&buffer[1], data, len);
    if (write(fd, buffer, len + 1) != (ssize_t)(len + 1)) return -1;
    return 0;
}

void delay_us(uint32_t period, void *intf_ptr) {
    (void)intf_ptr;
    usleep(period);
}
