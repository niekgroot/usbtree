/*
 * usbdump.c - dump the macOS USB topology as JSON for usbtree.
 *
 * Walks the IOUSB registry plane (controllers -> devices -> hubs -> devices),
 * and for every device also collects:
 *   - the upstream port node (IOService parent) and its properties
 *   - IOUSBHostInterface children (active alternate settings) and their drivers
 *   - downstream port nodes (for hubs / controllers)
 *   - raw configuration descriptors via IOUSBDeviceInterface (no device open needed)
 *   - speed / address via IOUSBDeviceInterface
 *
 * Build: cc -O2 -Wall -o usbdump usbdump.c -framework IOKit -framework CoreFoundation
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/usb/IOUSBLib.h>

static FILE *out;

/* ---------- JSON helpers ---------- */

static void jstr(const char *s) {
    fputc('"', out);
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        if (*p == '"' || *p == '\\') fprintf(out, "\\%c", *p);
        else if (*p < 0x20) fprintf(out, "\\u%04x", *p);
        else fputc(*p, out);
    }
    fputc('"', out);
}

static void jcfstr(CFStringRef s) {
    CFIndex len = CFStringGetMaximumSizeForEncoding(CFStringGetLength(s), kCFStringEncodingUTF8) + 1;
    char *buf = malloc(len);
    if (buf && CFStringGetCString(s, buf, len, kCFStringEncodingUTF8)) jstr(buf);
    else jstr("");
    free(buf);
}

static void jcf(CFTypeRef v);

static void jcfdict(CFDictionaryRef d) {
    CFIndex n = CFDictionaryGetCount(d);
    const void **keys = malloc(sizeof(void *) * (n ? n : 1));
    const void **vals = malloc(sizeof(void *) * (n ? n : 1));
    CFDictionaryGetKeysAndValues(d, keys, vals);
    fputc('{', out);
    for (CFIndex i = 0; i < n; i++) {
        if (i) fputc(',', out);
        if (CFGetTypeID(keys[i]) == CFStringGetTypeID()) {
            jcfstr(keys[i]);
        } else {
            CFStringRef desc = CFCopyDescription(keys[i]);
            jcfstr(desc);
            CFRelease(desc);
        }
        fputc(':', out);
        jcf(vals[i]);
    }
    fputc('}', out);
    free(keys);
    free(vals);
}

static void jcf(CFTypeRef v) {
    if (!v) { fputs("null", out); return; }
    CFTypeID t = CFGetTypeID(v);
    if (t == CFStringGetTypeID()) {
        jcfstr(v);
    } else if (t == CFNumberGetTypeID()) {
        if (CFNumberIsFloatType(v)) {
            double d = 0; CFNumberGetValue(v, kCFNumberDoubleType, &d);
            fprintf(out, "%.17g", d);
        } else {
            long long n = 0; CFNumberGetValue(v, kCFNumberLongLongType, &n);
            fprintf(out, "%lld", n);
        }
    } else if (t == CFBooleanGetTypeID()) {
        fputs(CFBooleanGetValue(v) ? "true" : "false", out);
    } else if (t == CFDataGetTypeID()) {
        /* encoded as {"$data": "hex"} so the reader can tell it from a string */
        const UInt8 *b = CFDataGetBytePtr(v);
        CFIndex n = CFDataGetLength(v);
        fputs("{\"$data\":\"", out);
        for (CFIndex i = 0; i < n; i++) fprintf(out, "%02x", b[i]);
        fputs("\"}", out);
    } else if (t == CFArrayGetTypeID()) {
        fputc('[', out);
        for (CFIndex i = 0; i < CFArrayGetCount(v); i++) {
            if (i) fputc(',', out);
            jcf(CFArrayGetValueAtIndex(v, i));
        }
        fputc(']', out);
    } else if (t == CFDictionaryGetTypeID()) {
        jcfdict(v);
    } else {
        CFStringRef desc = CFCopyDescription(v);
        jcfstr(desc);
        CFRelease(desc);
    }
}

/* ---------- registry helpers ---------- */

static void jentry_head(io_registry_entry_t e) {
    io_name_t name = "", cls = "";
    uint64_t id = 0;
    IORegistryEntryGetName(e, name);
    IOObjectGetClass(e, cls);
    IORegistryEntryGetRegistryEntryID(e, &id);
    fprintf(out, "\"id\":%llu,\"name\":", (unsigned long long)id);
    jstr(name);
    fputs(",\"class\":", out);
    jstr(cls);
}

static void jprops(io_registry_entry_t e) {
    CFMutableDictionaryRef p = NULL;
    fputs("\"props\":", out);
    if (IORegistryEntryCreateCFProperties(e, &p, kCFAllocatorDefault, 0) == KERN_SUCCESS && p) {
        /* very large diagnostic blobs are not useful here */
        CFDictionaryRemoveValue(p, CFSTR("IOKitDiagnostics"));
        jcf(p);
        CFRelease(p);
    } else {
        fputs("{}", out);
    }
}

static void jentry(io_registry_entry_t e) {
    fputc('{', out);
    jentry_head(e);
    fputc(',', out);
    jprops(e);
    fputc('}', out);
}

/* Collect port nodes below e in the IOService plane, without crossing into other devices. */
static int jports_rec(io_registry_entry_t e, int depth, int first) {
    io_iterator_t it;
    if (depth > 4 || IORegistryEntryGetChildIterator(e, kIOServicePlane, &it) != KERN_SUCCESS) return first;
    io_registry_entry_t c;
    while ((c = IOIteratorNext(it))) {
        if (IOObjectConformsTo(c, "IOUSBHostDevice")) { IOObjectRelease(c); continue; }
        if (IOObjectConformsTo(c, "AppleUSBHostPort")) {
            if (!first) fputc(',', out);
            first = 0;
            jentry(c);
        } else {
            first = jports_rec(c, depth + 1, first);
        }
        IOObjectRelease(c);
    }
    IOObjectRelease(it);
    return first;
}

static void jports(io_registry_entry_t e) {
    fputs("\"ports\":[", out);
    jports_rec(e, 0, 1);
    fputc(']', out);
}

/* Names of driver classes attached below an entry (stopping at devices/interfaces/ports). */
static void jdrivers(io_registry_entry_t e) {
    io_iterator_t it;
    fputs("\"drivers\":[", out);
    if (IORegistryEntryGetChildIterator(e, kIOServicePlane, &it) == KERN_SUCCESS) {
        io_registry_entry_t c;
        int first = 1;
        while ((c = IOIteratorNext(it))) {
            if (!IOObjectConformsTo(c, "IOUSBHostDevice") &&
                !IOObjectConformsTo(c, "IOUSBHostInterface") &&
                !IOObjectConformsTo(c, "AppleUSBHostPort") &&
                !IOObjectConformsTo(c, "IOUserClient")) {
                io_name_t cls = "";
                IOObjectGetClass(c, cls);
                if (!first) fputc(',', out);
                first = 0;
                jstr(cls);
            }
            IOObjectRelease(c);
        }
        IOObjectRelease(it);
    }
    fputc(']', out);
}

static void jinterfaces(io_registry_entry_t dev) {
    io_iterator_t it;
    fputs("\"interfaces\":[", out);
    if (IORegistryEntryGetChildIterator(dev, kIOServicePlane, &it) == KERN_SUCCESS) {
        io_registry_entry_t c;
        int first = 1;
        while ((c = IOIteratorNext(it))) {
            if (IOObjectConformsTo(c, "IOUSBHostInterface")) {
                if (!first) fputc(',', out);
                first = 0;
                fputc('{', out);
                jentry_head(c);
                fputc(',', out);
                jprops(c);
                fputc(',', out);
                jdrivers(c);
                fputc('}', out);
            }
            IOObjectRelease(c);
        }
        IOObjectRelease(it);
    }
    fputc(']', out);
}

static void jupstream_port(io_registry_entry_t dev) {
    io_registry_entry_t p = 0;
    fputs("\"port\":", out);
    if (IORegistryEntryGetParentEntry(dev, kIOServicePlane, &p) == KERN_SUCCESS) {
        if (IOObjectConformsTo(p, "AppleUSBHostPort")) jentry(p);
        else fputs("null", out);
        IOObjectRelease(p);
    } else {
        fputs("null", out);
    }
}

/* Descriptors and live state via the IOUSBDeviceInterface user client. */
static void jusbinfo(io_service_t dev) {
    IOCFPlugInInterface **plug = NULL;
    IOUSBDeviceInterface **d = NULL;
    SInt32 score = 0;

    fputs("\"usb\":", out);
    kern_return_t kr = IOCreatePlugInInterfaceForService(dev, kIOUSBDeviceUserClientTypeID,
                                                         kIOCFPlugInInterfaceID, &plug, &score);
    if (kr != KERN_SUCCESS || !plug) {
        fprintf(out, "{\"error\":\"IOCreatePlugInInterfaceForService failed: 0x%08x\"}", kr);
        return;
    }
    HRESULT hr = (*plug)->QueryInterface(plug, CFUUIDGetUUIDBytes(kIOUSBDeviceInterfaceID), (LPVOID *)&d);
    IODestroyPlugInInterface(plug);
    if (hr || !d) {
        fprintf(out, "{\"error\":\"QueryInterface failed: 0x%08x\"}", (unsigned)hr);
        return;
    }

    UInt8 speed = 0xff, ncfg = 0, cur = 0;
    USBDeviceAddress addr = 0;
    fputc('{', out);
    if ((*d)->GetDeviceSpeed(d, &speed) == kIOReturnSuccess) fprintf(out, "\"speed\":%u,", speed);
    if ((*d)->GetDeviceAddress(d, &addr) == kIOReturnSuccess) fprintf(out, "\"address\":%u,", addr);
    if ((*d)->GetConfiguration(d, &cur) == kIOReturnSuccess) fprintf(out, "\"current_config\":%u,", cur);
    (*d)->GetNumberOfConfigurations(d, &ncfg);

    fputs("\"configs\":[", out);
    for (UInt8 i = 0; i < ncfg; i++) {
        IOUSBConfigurationDescriptorPtr c = NULL;
        if (i) fputc(',', out);
        if ((*d)->GetConfigurationDescriptorPtr(d, i, &c) == kIOReturnSuccess && c) {
            UInt16 total = USBToHostWord(c->wTotalLength);
            const UInt8 *b = (const UInt8 *)c;
            fputc('"', out);
            for (UInt16 k = 0; k < total; k++) fprintf(out, "%02x", b[k]);
            fputc('"', out);
        } else {
            fputs("null", out);
        }
    }
    fputs("]}", out);
    (*d)->Release(d);
}

/* ---------- topology walk ---------- */

static void jdevice(io_registry_entry_t dev);

static void jusbchildren(io_registry_entry_t e) {
    io_iterator_t it;
    fputs("\"children\":[", out);
    if (IORegistryEntryGetChildIterator(e, kIOUSBPlane, &it) == KERN_SUCCESS) {
        io_registry_entry_t c;
        int first = 1;
        while ((c = IOIteratorNext(it))) {
            if (IOObjectConformsTo(c, "IOUSBHostDevice")) {
                if (!first) fputc(',', out);
                first = 0;
                jdevice(c);
            }
            IOObjectRelease(c);
        }
        IOObjectRelease(it);
    }
    fputc(']', out);
}

static void jdevice(io_registry_entry_t dev) {
    fputs("{\"kind\":\"device\",", out);
    jentry_head(dev);
    fputc(',', out);
    jprops(dev);
    fputc(',', out);
    jupstream_port(dev);
    fputc(',', out);
    jinterfaces(dev);
    fputc(',', out);
    jdrivers(dev);
    fputc(',', out);
    jports(dev);
    fputc(',', out);
    jusbinfo(dev);
    fputc(',', out);
    jusbchildren(dev);
    fputc('}', out);
}

int main(int argc, char **argv) {
    (void)argc; (void)argv;
    out = stdout;
    io_registry_entry_t root = IORegistryGetRootEntry(kIOMainPortDefault);
    io_iterator_t it;
    if (!root || IORegistryEntryGetChildIterator(root, kIOUSBPlane, &it) != KERN_SUCCESS) {
        fprintf(stderr, "usbdump: cannot open the IOUSB registry plane\n");
        return 1;
    }
    fputs("{\"version\":1,\"controllers\":[", out);
    io_registry_entry_t c;
    int first = 1;
    while ((c = IOIteratorNext(it))) {
        if (!first) fputc(',', out);
        first = 0;
        fputs("{\"kind\":\"controller\",", out);
        jentry_head(c);
        fputc(',', out);
        jprops(c);
        fputc(',', out);
        jports(c);
        fputc(',', out);
        jusbchildren(c);
        fputc('}', out);
        IOObjectRelease(c);
    }
    fputs("]}\n", out);
    IOObjectRelease(it);
    IOObjectRelease(root);
    return 0;
}
