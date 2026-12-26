#!/system/bin/sh
# WiFi STA + camera settings from SD card. Does nothing without sta/camera.conf.
# Android 4.2: mksh + a minimal toolbox (no cat/sed/ps), so shell builtins only.

SD=${SD:-/mnt/extsd/sta}
CONF=$SD/camera.conf
LOG=$SD/log.txt
RUN=${RUN:-/dev/sta}
MENU=${MENU:-/data/menu.cfg}
MOD=/system/vendor/modules

log() { print -r -- "$*" >> "$LOG"; sync; }

# Everything needed to find out why WiFi did not come up
diag() {
    {
        print -r -- "=== modules"
        while read -r l; do print -r -- "$l"; done < /proc/modules
        print -r -- "=== net: $(print -r -- /sys/class/net/*)"
        print -r -- "=== sdio: $(print -r -- /sys/bus/sdio/devices/*)"
        print -r -- "=== wifi-pm: $(print -r -- /proc/driver/wifi-pm/*)"
        print -r -- "=== wlan.driver.status: $(getprop wlan.driver.status)"
        print -r -- "=== kernel log"
        n=0
        while [ $n -lt 4000 ] && read -t 2 -r l; do
            print -r -- "$l"; n=$((n+1))
        done < /proc/kmsg
    } >> "$LOG" 2>&1
    sync
}

i=0
while [ ! -f "$CONF" ]; do
    [ $i -ge 60 ] && exit 0
    sleep 1; i=$((i+1))
done

# A newer copy on the card replaces the built-in script (no reflashing needed)
if [ -z "$FROM_SD" ] && [ -f "$SD/sta.sh" ]; then
    export FROM_SD=1
    exec /system/bin/sh "$SD/sta.sh"
fi

SSID= PSK= IP= NETMASK=255.255.255.0 AUTOSTART= TAKEOVER= LOGCAT= CAM=
CR=$'\r' BOM=$'\xef\xbb\xbf' NL=$'\n'
while IFS= read -r line || [ -n "$line" ]; do
    line=${line#$BOM}; line=${line%$CR}
    case $line in
        \#*) continue ;;
        *=*) ;;
        *) continue ;;
    esac
    key=${line%%=*}; key=${key%% *}; val=${line#*=}
    case $key in
        ssid)      SSID=$val ;;
        password)  PSK=$val ;;
        ip)        IP=$val ;;
        netmask)   NETMASK=$val ;;
        autostart) AUTOSTART=$val ;;
        takeover)  TAKEOVER=$val ;;
        logcat)    LOGCAT=$val ;;
        cam.*)     CAM="$CAM${key#cam.}=$val$NL" ;;
    esac
done < "$CONF"

print -r -- "--- start" > "$LOG"

# what the camera application and its network library report (for debugging)
[ "$LOGCAT" = 1 ] && /system/bin/logcat -v time > "$SD/logcat.txt" 2>&1 &

# STA cannot share the radio with the stock access point
[ -n "$SSID" ] && [ "$TAKEOVER" != 1 ] && CAM="${CAM}switch.wifi=0$NL"

# Camera settings: rewrite matching keys in menu.cfg (read by sdv on next boot)
if [ -n "$CAM" ] && [ -f "$MENU" ]; then
    sec= changed=0
    : > "$MENU.new"
    while IFS= read -r line || [ -n "$line" ]; do
        case $line in
            \[*\]*) sec=${line#\[}; sec=${sec%%\]*} ;;
            \#*) ;;
            *=*)
                name=${line%%=*}; name=${name%% *}
                old=${line#*=}; old=${old%$CR}; old=${old## }
                rest=$CAM
                while [ -n "$rest" ]; do
                    item=${rest%%$NL*}; rest=${rest#*$NL}
                    if [ "${item%%=*}" = "$sec.$name" ]; then
                        new=${item#*=}
                        case $new in
                            ""|*[!0-9]*) log "bad value: cam.$item" ;;
                            "$old") ;;
                            *) line="$name=$new"; changed=1; log "set $sec.$name=$new" ;;
                        esac
                    fi
                done ;;
        esac
        print -r -- "$line" >> "$MENU.new"
    done < "$MENU"
    if [ $changed = 1 ]; then
        cp "$MENU.new" "$MENU" && log "settings saved, restart the camera to apply"
        sync
    fi
    rm "$MENU.new"
fi

[ -z "$SSID" ] && { log "no ssid, WiFi untouched"; exit 0; }

mkdir $RUN 2>/dev/null; chmod 755 $RUN

if [ -n "$PSK" ] && [ ! -f "$SD/wpa_supplicant" ]; then
    log "ERROR: put an ARM wpa_supplicant binary into the sta folder"; exit 1
fi
if [ ! -f "$SD/wpa_supplicant" ]; then
    log "ERROR: wpa_supplicant is required (open networks too)"; exit 1
fi
cp "$SD/wpa_supplicant" $RUN/wpa_supplicant; chmod 755 $RUN/wpa_supplicant

# pids of processes with this exact name
pids() {
    for f in /proc/[0-9]*/comm; do
        c=
        read -r c 2>/dev/null < "$f"
        [ "$c" = "$1" ] || continue
        f=${f%/comm}
        # a killed process stays listed as a zombie until the camera app reaps it
        state=
        read -r x y state z 2>/dev/null < "$f/stat"
        [ "$state" = Z ] || print -r -- "${f##*/}"
    done
}

ports() { log "=== netstat: $1"; netstat >> "$LOG" 2>&1; }

# takeover: wait until the camera application has started its own access point
# (and whatever servers come with it), then remove only the access point
if [ "$TAKEOVER" = 1 ]; then
    log "waiting for WiFi to be switched on in the camera"
    while [ -z "$(pids hostapd)" ]; do sleep 2; done
    sleep 15
    ports "stock access point"
    for p in $(pids dnsmasq) $(pids hostapd); do kill $p; done
    sleep 3
    for p in $(pids dnsmasq) $(pids hostapd); do
        log "pid $p ignored TERM, using KILL"; kill -9 $p
    done
    sleep 2
    # never join a home network while still handing out DHCP leases
    if [ -n "$(pids dnsmasq)$(pids hostapd)" ]; then
        log "ERROR: still running: dnsmasq=$(pids dnsmasq) hostapd=$(pids hostapd)"; exit 1
    fi
    ifconfig wlan0 down
    ifconfig wlan0 0.0.0.0
fi

# let the camera application finish its own start-up (it loads the same modules)
sleep 10
for m in xradio_mac xradio_core xradio_wlan; do
    loaded=0
    while read -r name rest; do
        [ "$name" = "$m" ] && loaded=1
    done < /proc/modules
    if [ $loaded = 1 ]; then
        log "$m: already loaded"
    else
        insmod $MOD/$m.ko >> "$LOG" 2>&1
        log "$m: insmod exit $?"
    fi
done
i=0
while [ ! -d /sys/class/net/wlan0 ]; do
    [ $i -ge 60 ] && { log "ERROR: no wlan0"; diag; exit 1; }
    sleep 1; i=$((i+1))
done
log "wlan0 is present"
ifconfig wlan0 up

{
    print -r -- "ap_scan=1"
    print -r -- "network={"
    print -r -- "    ssid=\"$SSID\""
    print -r -- "    scan_ssid=1"
    if [ -n "$PSK" ]; then
        print -r -- "    psk=\"$PSK\""
    else
        print -r -- "    key_mgmt=NONE"
    fi
    print -r -- "}"
} > $RUN/wpa.conf
chmod 644 $RUN/wpa.conf

$RUN/wpa_supplicant -iwlan0 -Dwext -c$RUN/wpa.conf >> "$LOG" 2>&1 &

i=0 link=0
while [ $i -lt 40 ]; do
    read link 2>/dev/null < /sys/class/net/wlan0/carrier
    [ "$link" = 1 ] && break
    sleep 1; i=$((i+1))
done
if [ "$link" = 1 ]; then
    log "associated"
else
    log "WARNING: not associated (check ssid/password)"; diag
fi

if [ -n "$IP" ]; then
    ifconfig wlan0 $IP netmask $NETMASK
    log "static ip $IP"
else
    /system/bin/dhcpcd -ABKL wlan0 >> "$LOG" 2>&1 &
    i=0 addr=
    while [ $i -lt 30 ]; do
        addr=$(getprop dhcp.wlan0.ipaddress)
        [ -n "$addr" ] && break
        sleep 1; i=$((i+1))
    done
    log "dhcp ip: ${addr:-none}"
fi

sleep 5
ports "connected to $SSID"

if [ -n "$AUTOSTART" ] && [ -f "$SD/$AUTOSTART" ]; then
    cp "$SD/$AUTOSTART" $RUN/autostart; chmod 755 $RUN/autostart
    $RUN/autostart >> "$LOG" 2>&1 &
    log "started $AUTOSTART"
fi
wait
