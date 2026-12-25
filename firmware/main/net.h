#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
void net_start(void);                       /* STA if credentials exist, else provisioning AP */
bool net_connected(void);
bool net_provisioning(void);                /* SoftAP provisioning active */
void net_ip(char *out, size_t len);
int net_rssi(void);
void net_set_credentials(const char *ssid, const char *pass);   /* saved by esp_wifi; reboot to apply */

/* Scans for nearby APs (blocks ~a few seconds). Fills out[] (caller-owned, max entries)
 * with SSID and RSSI, strongest first, duplicates (same SSID seen on multiple channels/
 * BSSIDs) collapsed to their best RSSI. Returns the number of entries written. */
typedef struct { char ssid[33]; int8_t rssi; bool secure; } net_ap_t;
int net_scan(net_ap_t *out, int max);
