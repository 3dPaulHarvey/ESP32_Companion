#include "oled_display.h"
#include "boards/seeedstudio-s3-wifi/board_config.h"
#include <esp_err.h>
#include <esp_lvgl_port.h>

static_assert(DISPLAY_WIDTH == 128 && DISPLAY_HEIGHT == 64);

OledDisplay::OledDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel)
    : panel_io_(panel_io), panel_(panel) {
    lvgl_port_cfg_t port_cfg = ESP_LVGL_PORT_INIT_CONFIG();
    port_cfg.task_priority = 1;
    port_cfg.task_stack = 6144;
    port_cfg.task_affinity = 1;
    ESP_ERROR_CHECK(lvgl_port_init(&port_cfg));
    const lvgl_port_display_cfg_t display_cfg = {
        .io_handle = panel_io_,
        .panel_handle = panel_,
        .control_handle = nullptr,
        .buffer_size = DISPLAY_WIDTH * DISPLAY_HEIGHT,
        .double_buffer = false,
        .trans_size = 0,
        .hres = DISPLAY_WIDTH,
        .vres = DISPLAY_HEIGHT,
        .monochrome = true,
        .rotation = { .swap_xy = false, .mirror_x = DISPLAY_MIRROR_X, .mirror_y = DISPLAY_MIRROR_Y },
        .flags = { .buff_dma = 1, .buff_spiram = 0, .sw_rotate = 0,
                   .full_refresh = 0, .direct_mode = 0 },
    };
    display_ = lvgl_port_add_disp(&display_cfg);
    ESP_ERROR_CHECK(display_ ? ESP_OK : ESP_FAIL);
    SetupUI();
    DisplayLockGuard lock(this);
    // The LVGL task already holds the port lock when it invokes this timer.
    // Setters take the same lock. Coalesce updates to protect audio timing.
    refresh_timer_ = lv_timer_create([](lv_timer_t* timer) {
        static_cast<OledDisplay*>(lv_timer_get_user_data(timer))->RenderPending();
    }, companion_display::kRefreshMs, this);
    ESP_ERROR_CHECK(refresh_timer_ ? ESP_OK : ESP_ERR_NO_MEM);
}

OledDisplay::~OledDisplay() {
    {
        DisplayLockGuard lock(this);
        if (refresh_timer_) lv_timer_delete(refresh_timer_);
        if (container_) lv_obj_delete(container_);
    }
    if (display_) lvgl_port_remove_disp(display_);
    lvgl_port_deinit();
    if (panel_) esp_lcd_panel_del(panel_);
    if (panel_io_) esp_lcd_panel_io_del(panel_io_);
}

bool OledDisplay::Lock(int timeout_ms) { return lvgl_port_lock(timeout_ms); }
void OledDisplay::Unlock() { lvgl_port_unlock(); }

void OledDisplay::SetStatus(const char* status) {
    DisplayLockGuard lock(this);
    pending_.status.Assign(status);
}

void OledDisplay::SetDiagnostics(const char* link, const char* detail, const char* hint) {
    DisplayLockGuard lock(this);
    pending_.link.Assign(link);
    pending_.detail.Assign(detail);
    pending_.hint.Assign(hint);
}

void OledDisplay::SetFaceState(FaceState) {
    // Compatibility with the voice workflow; diagnostics replace the face.
}

void OledDisplay::RenderPending() {
    const auto render = [](lv_obj_t* label, const auto& pending, auto& rendered) {
        if (pending == rendered) return;
        lv_label_set_text(label, pending.c_str());
        rendered = pending;
    };
    render(labels_[0], pending_.status, rendered_.status);
    render(labels_[1], pending_.link, rendered_.link);
    render(labels_[2], pending_.detail, rendered_.detail);
    render(labels_[3], pending_.hint, rendered_.hint);
}

void OledDisplay::SetupUI() {
    DisplayLockGuard lock(this);
    auto screen = lv_display_get_screen_active(display_);
    lv_obj_set_style_bg_color(screen, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(screen, LV_OPA_COVER, 0);

    container_ = lv_obj_create(screen);
    lv_obj_set_size(container_, DISPLAY_WIDTH, DISPLAY_HEIGHT);
    lv_obj_set_pos(container_, 0, 0);
    lv_obj_set_style_pad_all(container_, 0, 0);
    lv_obj_set_style_border_width(container_, 0, 0);
    lv_obj_set_style_radius(container_, 0, 0);
    lv_obj_set_style_bg_color(container_, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(container_, LV_OPA_COVER, 0);
    lv_obj_set_style_layout(container_, LV_LAYOUT_NONE, 0);
    lv_obj_remove_flag(container_, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_scrollbar_mode(container_, LV_SCROLLBAR_MODE_OFF);

    // Montserrat 14 has a 16-pixel line height: one heading and three details.
    // Fixed rows and ellipses avoid wrapping, scrolling and animation work.
    for (unsigned row = 0; row < 4; ++row) {
        auto label = lv_label_create(container_);
        labels_[row] = label;
        lv_obj_set_size(label, DISPLAY_WIDTH, 16);
        lv_obj_set_pos(label, 0, row * 16);
        lv_obj_set_style_text_font(label, &lv_font_montserrat_14, 0);
        lv_obj_set_style_text_color(label, row == 0 ? lv_color_white() : lv_color_black(), 0);
        lv_obj_set_style_bg_color(label, row == 0 ? lv_color_black() : lv_color_white(), 0);
        lv_obj_set_style_bg_opa(label, LV_OPA_COVER, 0);
        lv_obj_set_style_pad_all(label, 0, 0);
        lv_obj_set_style_text_align(label, row == 0 ? LV_TEXT_ALIGN_CENTER : LV_TEXT_ALIGN_LEFT, 0);
        lv_label_set_long_mode(label, LV_LABEL_LONG_MODE_DOTS);
        lv_label_set_text(label, "");
    }

    pending_.status.Assign("BOOT");
    pending_.link.Assign("WiFi starting");
    pending_.detail.Assign("Loading audio");
    pending_.hint.Assign("Please wait");
    RenderPending();
}
