/*
 * Click-through, focus-free Wayland overlay surface using zwlr_layer_shell_v1.
 * Keeps a single long-lived wl_display connection and submits ARGB32 buffers
 * on the OVERLAY layer with keyboard_interactivity = NONE so KWin never steals
 * focus from Gamescope.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <wayland-client.h>

/* ---- Minimal zwlr_layer_shell_v1 / zwlr_layer_surface_v1 protocol ---- */

struct zwlr_layer_shell_v1;
struct zwlr_layer_surface_v1;

enum {
    ZWLR_LAYER_SHELL_V1_LAYER_OVERLAY = 3,
    ZWLR_LAYER_SURFACE_V1_ANCHOR_TOP = 1,
    ZWLR_LAYER_SURFACE_V1_ANCHOR_LEFT = 4,
    ZWLR_LAYER_SURFACE_V1_KEYBOARD_INTERACTIVITY_NONE = 0,
};

static const struct wl_interface *wlr_layer_shell_types[] = {
    NULL, NULL, NULL, NULL,
    NULL, NULL, NULL, NULL,
    NULL, /* 8: zwlr_layer_surface_v1 (filled at init) */
    &wl_surface_interface,
    &wl_output_interface,
};

static const struct wl_message zwlr_layer_shell_v1_requests[] = {
    { "get_layer_surface", "no?ous", wlr_layer_shell_types + 8 },
    { "destroy", "3", wlr_layer_shell_types + 0 },
};

static struct wl_interface zwlr_layer_shell_v1_interface = {
    "zwlr_layer_shell_v1", 4,
    2, zwlr_layer_shell_v1_requests,
    0, NULL,
};

static const struct wl_message zwlr_layer_surface_v1_requests[] = {
    { "set_size", "uu", wlr_layer_shell_types + 0 },
    { "set_anchor", "u", wlr_layer_shell_types + 0 },
    { "set_exclusive_zone", "i", wlr_layer_shell_types + 0 },
    { "set_margin", "iiii", wlr_layer_shell_types + 0 },
    { "set_keyboard_interactivity", "u", wlr_layer_shell_types + 0 },
    { "get_popup", "o", wlr_layer_shell_types + 0 },
    { "ack_configure", "u", wlr_layer_shell_types + 0 },
    { "destroy", "", wlr_layer_shell_types + 0 },
};

static const struct wl_message zwlr_layer_surface_v1_events[] = {
    { "configure", "uuu", wlr_layer_shell_types + 0 },
    { "closed", "", wlr_layer_shell_types + 0 },
};

static struct wl_interface zwlr_layer_surface_v1_interface = {
    "zwlr_layer_surface_v1", 4,
    8, zwlr_layer_surface_v1_requests,
    2, zwlr_layer_surface_v1_events,
};

struct zwlr_layer_surface_v1_listener {
    void (*configure)(void *data, struct zwlr_layer_surface_v1 *surface,
                      uint32_t serial, uint32_t width, uint32_t height);
    void (*closed)(void *data, struct zwlr_layer_surface_v1 *surface);
};

static inline struct zwlr_layer_surface_v1 *
layer_shell_get_surface(struct zwlr_layer_shell_v1 *shell,
                        struct wl_surface *surface,
                        struct wl_output *output,
                        uint32_t layer,
                        const char *ns) {
    struct wl_proxy *id = wl_proxy_marshal_flags(
        (struct wl_proxy *)shell, 0, &zwlr_layer_surface_v1_interface,
        wl_proxy_get_version((struct wl_proxy *)shell), 0,
        NULL, surface, output, layer, ns);
    return (struct zwlr_layer_surface_v1 *)id;
}

static inline void layer_surface_set_size(struct zwlr_layer_surface_v1 *s, uint32_t w, uint32_t h) {
    wl_proxy_marshal_flags((struct wl_proxy *)s, 0, NULL,
                           wl_proxy_get_version((struct wl_proxy *)s), 0, w, h);
}

static inline void layer_surface_set_anchor(struct zwlr_layer_surface_v1 *s, uint32_t anchor) {
    wl_proxy_marshal_flags((struct wl_proxy *)s, 1, NULL,
                           wl_proxy_get_version((struct wl_proxy *)s), 0, anchor);
}

static inline void layer_surface_set_exclusive_zone(struct zwlr_layer_surface_v1 *s, int32_t zone) {
    wl_proxy_marshal_flags((struct wl_proxy *)s, 2, NULL,
                           wl_proxy_get_version((struct wl_proxy *)s), 0, zone);
}

static inline void layer_surface_set_margin(struct zwlr_layer_surface_v1 *s,
                                            int32_t top, int32_t right, int32_t bottom, int32_t left) {
    wl_proxy_marshal_flags((struct wl_proxy *)s, 3, NULL,
                           wl_proxy_get_version((struct wl_proxy *)s), 0, top, right, bottom, left);
}

static inline void layer_surface_set_keyboard_interactivity(struct zwlr_layer_surface_v1 *s, uint32_t mode) {
    wl_proxy_marshal_flags((struct wl_proxy *)s, 4, NULL,
                           wl_proxy_get_version((struct wl_proxy *)s), 0, mode);
}

static inline void layer_surface_ack_configure(struct zwlr_layer_surface_v1 *s, uint32_t serial) {
    wl_proxy_marshal_flags((struct wl_proxy *)s, 6, NULL,
                           wl_proxy_get_version((struct wl_proxy *)s), 0, serial);
}

static inline void layer_surface_destroy(struct zwlr_layer_surface_v1 *s) {
    wl_proxy_marshal_flags((struct wl_proxy *)s, 7, NULL,
                           wl_proxy_get_version((struct wl_proxy *)s), WL_MARSHAL_FLAG_DESTROY);
}

static inline void layer_shell_destroy(struct zwlr_layer_shell_v1 *s) {
    if (wl_proxy_get_version((struct wl_proxy *)s) >= 3) {
        wl_proxy_marshal_flags((struct wl_proxy *)s, 1, NULL,
                               wl_proxy_get_version((struct wl_proxy *)s), WL_MARSHAL_FLAG_DESTROY);
    } else {
        wl_proxy_destroy((struct wl_proxy *)s);
    }
}

/* ---- Overlay state & SHM buffer pool ---- */

typedef struct {
    struct wl_buffer *buffer;
    void *data;
    size_t size;
    int width;
    int height;
    int busy;
} ShmSlot;

typedef struct {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_compositor *compositor;
    struct wl_shm *shm;
    struct zwlr_layer_shell_v1 *layer_shell;
    struct wl_surface *surface;
    struct zwlr_layer_surface_v1 *layer_surface;
    int configured;
    int closed;
    int last_x;
    int last_y;
    int last_w;
    int last_h;
    ShmSlot slots[2];
    char ns[64];
} WlOverlay;

static void buffer_release(void *data, struct wl_buffer *buffer) {
    (void)buffer;
    ShmSlot *slot = (ShmSlot *)data;
    slot->busy = 0;
}

static const struct wl_buffer_listener buffer_listener = {
    .release = buffer_release,
};

static void destroy_slot(ShmSlot *slot) {
    if (slot->buffer) {
        wl_buffer_destroy(slot->buffer);
        slot->buffer = NULL;
    }
    if (slot->data) {
        munmap(slot->data, slot->size);
        slot->data = NULL;
    }
    slot->size = 0;
    slot->width = 0;
    slot->height = 0;
    slot->busy = 0;
}

static int ensure_slot(WlOverlay *ov, ShmSlot *slot, int width, int height) {
    if (slot->buffer && slot->width == width && slot->height == height) {
        return 0;
    }
    destroy_slot(slot);
    size_t stride = (size_t)width * 4u;
    size_t size = stride * (size_t)height;
    int fd = memfd_create("ok-sp-overlay", MFD_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    if (ftruncate(fd, (off_t)size) < 0) {
        close(fd);
        return -1;
    }
    void *data = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (data == MAP_FAILED) {
        close(fd);
        return -1;
    }
    struct wl_shm_pool *pool = wl_shm_create_pool(ov->shm, fd, (int32_t)size);
    close(fd);
    if (!pool) {
        munmap(data, size);
        return -1;
    }
    struct wl_buffer *buf = wl_shm_pool_create_buffer(
        pool, 0, width, height, (int32_t)stride, WL_SHM_FORMAT_ARGB8888);
    wl_shm_pool_destroy(pool);
    if (!buf) {
        munmap(data, size);
        return -1;
    }
    wl_buffer_add_listener(buf, &buffer_listener, slot);
    slot->buffer = buf;
    slot->data = data;
    slot->size = size;
    slot->width = width;
    slot->height = height;
    slot->busy = 0;
    return 0;
}

static void on_configure(void *data, struct zwlr_layer_surface_v1 *surface,
                         uint32_t serial, uint32_t width, uint32_t height) {
    (void)width;
    (void)height;
    WlOverlay *ov = (WlOverlay *)data;
    layer_surface_ack_configure(surface, serial);
    ov->configured = 1;
}

static void on_closed(void *data, struct zwlr_layer_surface_v1 *surface) {
    (void)surface;
    WlOverlay *ov = (WlOverlay *)data;
    ov->closed = 1;
}

static const struct zwlr_layer_surface_v1_listener layer_surface_listener = {
    .configure = on_configure,
    .closed = on_closed,
};

static void registry_global(void *data, struct wl_registry *registry,
                            uint32_t name, const char *interface, uint32_t version) {
    WlOverlay *ov = (WlOverlay *)data;
    if (strcmp(interface, wl_compositor_interface.name) == 0) {
        uint32_t v = version < 4 ? version : 4;
        ov->compositor = wl_registry_bind(registry, name, &wl_compositor_interface, v);
    } else if (strcmp(interface, wl_shm_interface.name) == 0) {
        ov->shm = wl_registry_bind(registry, name, &wl_shm_interface, 1);
    } else if (strcmp(interface, zwlr_layer_shell_v1_interface.name) == 0) {
        uint32_t v = version < 4 ? version : 4;
        ov->layer_shell = wl_registry_bind(registry, name, &zwlr_layer_shell_v1_interface, v);
    }
}

static void registry_global_remove(void *data, struct wl_registry *registry, uint32_t name) {
    (void)data;
    (void)registry;
    (void)name;
}

static const struct wl_registry_listener registry_listener = {
    .global = registry_global,
    .global_remove = registry_global_remove,
};

static void teardown_surface(WlOverlay *ov) {
    if (ov->layer_surface) {
        layer_surface_destroy(ov->layer_surface);
        ov->layer_surface = NULL;
    }
    if (ov->surface) {
        wl_surface_destroy(ov->surface);
        ov->surface = NULL;
    }
    ov->configured = 0;
    ov->closed = 0;
    ov->last_x = ov->last_y = ov->last_w = ov->last_h = -1;
}

static int ensure_surface(WlOverlay *ov, int x, int y, int width, int height) {
    if (ov->closed) {
        teardown_surface(ov);
    }
    if (ov->surface && ov->layer_surface) {
        if (x != ov->last_x || y != ov->last_y) {
            layer_surface_set_margin(ov->layer_surface, y, 0, 0, x);
            ov->last_x = x;
            ov->last_y = y;
        }
        if (width != ov->last_w || height != ov->last_h) {
            layer_surface_set_size(ov->layer_surface, (uint32_t)width, (uint32_t)height);
            ov->last_w = width;
            ov->last_h = height;
        }
        return 0;
    }

    ov->surface = wl_compositor_create_surface(ov->compositor);
    if (!ov->surface) {
        return -1;
    }
    struct wl_region *empty = wl_compositor_create_region(ov->compositor);
    if (empty) {
        wl_surface_set_input_region(ov->surface, empty);
        wl_region_destroy(empty);
    }
    ov->layer_surface = layer_shell_get_surface(
        ov->layer_shell, ov->surface, NULL, ZWLR_LAYER_SHELL_V1_LAYER_OVERLAY, ov->ns);
    if (!ov->layer_surface) {
        teardown_surface(ov);
        return -1;
    }
    wl_proxy_add_listener((struct wl_proxy *)ov->layer_surface,
                          (void (**)(void))&layer_surface_listener, ov);
    layer_surface_set_anchor(ov->layer_surface,
                             ZWLR_LAYER_SURFACE_V1_ANCHOR_TOP | ZWLR_LAYER_SURFACE_V1_ANCHOR_LEFT);
    layer_surface_set_exclusive_zone(ov->layer_surface, -1);
    layer_surface_set_keyboard_interactivity(ov->layer_surface,
                                             ZWLR_LAYER_SURFACE_V1_KEYBOARD_INTERACTIVITY_NONE);
    layer_surface_set_size(ov->layer_surface, (uint32_t)width, (uint32_t)height);
    layer_surface_set_margin(ov->layer_surface, y, 0, 0, x);
    ov->last_x = x;
    ov->last_y = y;
    ov->last_w = width;
    ov->last_h = height;
    ov->configured = 0;

    wl_surface_commit(ov->surface);
    if (wl_display_roundtrip(ov->display) < 0 || !ov->configured) {
        teardown_surface(ov);
        return -1;
    }
    return 0;
}

/* ---- Exported C API ---- */

void *wl_overlay_create(const char *ns) {
    wlr_layer_shell_types[8] = &zwlr_layer_surface_v1_interface;

    WlOverlay *ov = (WlOverlay *)calloc(1, sizeof(WlOverlay));
    if (!ov) {
        return NULL;
    }
    if (ns && ns[0]) {
        strncpy(ov->ns, ns, sizeof(ov->ns) - 1);
    } else {
        strcpy(ov->ns, "ok-sp-overlay");
    }
    ov->last_x = ov->last_y = ov->last_w = ov->last_h = -1;

    ov->display = wl_display_connect(NULL);
    if (!ov->display) {
        free(ov);
        return NULL;
    }
    ov->registry = wl_display_get_registry(ov->display);
    if (!ov->registry) {
        wl_display_disconnect(ov->display);
        free(ov);
        return NULL;
    }
    wl_registry_add_listener(ov->registry, &registry_listener, ov);
    if (wl_display_roundtrip(ov->display) < 0 || !ov->compositor || !ov->shm || !ov->layer_shell) {
        if (ov->layer_shell) layer_shell_destroy(ov->layer_shell);
        if (ov->shm) wl_shm_destroy(ov->shm);
        if (ov->compositor) wl_compositor_destroy(ov->compositor);
        wl_registry_destroy(ov->registry);
        wl_display_disconnect(ov->display);
        free(ov);
        return NULL;
    }
    return ov;
}

int wl_overlay_present(void *handle, int x, int y, int width, int height,
                       const void *argb32, int src_stride) {
    WlOverlay *ov = (WlOverlay *)handle;
    if (!ov || !argb32 || width <= 0 || height <= 0 || src_stride < width * 4) {
        return -1;
    }
    wl_display_dispatch_pending(ov->display);
    if (ensure_surface(ov, x, y, width, height) < 0) {
        return -1;
    }

    ShmSlot *slot = !ov->slots[0].busy ? &ov->slots[0] : &ov->slots[1];
    if (slot->busy) {
        wl_display_roundtrip(ov->display);
        slot = !ov->slots[0].busy ? &ov->slots[0] : &ov->slots[1];
        if (slot->busy) {
            return 0;
        }
    }
    if (ensure_slot(ov, slot, width, height) < 0) {
        return -1;
    }

    size_t dst_stride = (size_t)width * 4u;
    const uint8_t *src = (const uint8_t *)argb32;
    uint8_t *dst = (uint8_t *)slot->data;
    if ((size_t)src_stride == dst_stride) {
        memcpy(dst, src, dst_stride * (size_t)height);
    } else {
        for (int row = 0; row < height; ++row) {
            memcpy(dst + (size_t)row * dst_stride, src + (size_t)row * (size_t)src_stride, dst_stride);
        }
    }

    slot->busy = 1;
    wl_surface_attach(ov->surface, slot->buffer, 0, 0);
    wl_surface_damage_buffer(ov->surface, 0, 0, width, height);
    wl_surface_commit(ov->surface);
    return wl_display_flush(ov->display) < 0 ? -1 : 0;
}

void wl_overlay_hide(void *handle) {
    WlOverlay *ov = (WlOverlay *)handle;
    if (!ov || !ov->surface) {
        return;
    }
    teardown_surface(ov);
    wl_display_flush(ov->display);
}

void wl_overlay_destroy(void *handle) {
    WlOverlay *ov = (WlOverlay *)handle;
    if (!ov) {
        return;
    }
    teardown_surface(ov);
    destroy_slot(&ov->slots[0]);
    destroy_slot(&ov->slots[1]);
    if (ov->layer_shell) layer_shell_destroy(ov->layer_shell);
    if (ov->shm) wl_shm_destroy(ov->shm);
    if (ov->compositor) wl_compositor_destroy(ov->compositor);
    if (ov->registry) wl_registry_destroy(ov->registry);
    if (ov->display) wl_display_disconnect(ov->display);
    free(ov);
}
