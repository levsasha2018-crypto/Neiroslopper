// GPL-3.0-or-later. Local read-only discovery for the JD plotter.
#ifdef JD_DGUS_NATIVE
#include "Module.h"
#include "Machine/MachineConfig.h"
#include <Arduino.h>
#include <WiFi.h>
#include <lwip/sockets.h>
#include <cstring>
#include <cstdio>

namespace {
constexpr uint16_t discoveryPort = 8889;
constexpr char requestPrefix[] = "JD-FIND/1 ";
constexpr size_t nonceSize = 16;
constexpr size_t prefixSize = sizeof(requestPrefix) - 1;

class Discovery : public Module {
    int listener = -1;
    uint32_t lastBind = 0;

public:
    explicit Discovery(const char* name) : Module(name) {}

    void poll() override {
        if (!config || config->_name != "JD_Plotter_DLC32_V22") return;
        if (listener < 0) {
            const uint32_t now = millis();
            if (uint32_t(now - lastBind) < 1000) return;
            lastBind = now;
            listener = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
            if (listener < 0) return;
            sockaddr_in address{};
            address.sin_family = AF_INET;
            address.sin_port = htons(discoveryPort);
            address.sin_addr.s_addr = htonl(INADDR_ANY);
            if (bind(listener, reinterpret_cast<sockaddr*>(&address), sizeof(address)) < 0) {
                deinit();
                return;
            }
        }
        char packet[prefixSize + nonceSize + 1]{};
        sockaddr_in peer{};
        socklen_t peerLength = sizeof(peer);
        const int count = recvfrom(listener, packet, sizeof(packet), MSG_DONTWAIT,
                                   reinterpret_cast<sockaddr*>(&peer), &peerLength);
        if (count != int(prefixSize + nonceSize) || std::memcmp(packet, requestPrefix, prefixSize)) return;
        const uint32_t ip = ntohl(peer.sin_addr.s_addr);
        if ((ip >> 24) != 10 && (ip >> 20) != 0xac1 && (ip >> 16) != 0xc0a8) return;
        for (size_t i = prefixSize; i < prefixSize + nonceSize; ++i) {
            const char c = packet[i];
            if ((c < '0' || c > '9') && (c < 'a' || c > 'f')) return;
        }
        uint8_t mac[6]{};
        WiFi.macAddress(mac);
        char reply[48]{};
        const int length = std::snprintf(reply, sizeof(reply), "JD-MKS/1 %s %02X-%02X-%02X-%02X-%02X-%02X",
                                         packet + prefixSize, unsigned(mac[0]), unsigned(mac[1]), unsigned(mac[2]),
                                         unsigned(mac[3]), unsigned(mac[4]), unsigned(mac[5]));
        if (length > 0 && length < int(sizeof(reply))) {
            sendto(listener, reply, length, MSG_DONTWAIT, reinterpret_cast<sockaddr*>(&peer), peerLength);
        }
    }

    void deinit() override {
        if (listener >= 0) close(listener);
        listener = -1;
    }
};

ModuleFactory::InstanceBuilder<Discovery> __attribute__((init_priority(113))) jd_discovery("jd_mks_discovery", true);
}
#endif
