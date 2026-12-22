#ifndef OLED_DISPLAY_H
#define OLED_DISPLAY_H

#include "display.h"
#include "diagnostic_text.h"
#include <lvgl.h>
#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>

class OledDisplay : public Display {
public:
    OledDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel);
    ~OledDisplay() override;
    void SetStatus(const char* status) override;
    void SetDiagnostics(const char* link, const char* detail, const char* hint) override;
    void SetFaceState(FaceState state) override;

private:
    esp_lcd_panel_io_handle_t panel_io_;
    esp_lcd_panel_handle_t panel_;
    lv_display_t* display_ = nullptr;
    lv_timer_t* refresh_timer_ = nullptr;
    lv_obj_t* container_ = nullptr;
    lv_obj_t* labels_[4]{};
    companion_display::Frame pending_;
    companion_display::Frame rendered_;

    void SetupUI();
    void RenderPending();
    bool Lock(int timeout_ms = 0) override;
    void Unlock() override;
};

#endif
