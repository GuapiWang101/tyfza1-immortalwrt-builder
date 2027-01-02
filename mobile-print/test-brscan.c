/*
 * 针对修补后 libsane-brother (DCP-7040) 的 C 级离线回归测试。
 * 在 ARM64 构建阶段使用 --wrap 桩替换 libusb 与时间调用，直接链接真实目标文件验证：
 *   - P0-01: USB 读错/超时绝不静默转为 SCAN_EOF 或补白交付
 *   - P1-01: QueryScanInfoProc 校验生效、ScanStart 拦截平板/ADF 来源不匹配并清理设备
 *   - P1-02: WriteDeviceData / PageScanStart / Q&I 命令严格检查短写与负返回
 */
#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>

#include <usb.h>
#include <sane/sane.h>

#include "brother.h"
#include "brother_devaccs.h"
#include "brother_devinfo.h"
#include "brother_modelinf.h"
#include "brother_scanner.h"

extern LPSTR lpRxBuff;
extern LPBYTE lpRxTempBuff;
extern DWORD dwRxTempBuffLength;
extern LPSTR lpFwTempBuff;
extern int FwTempBuffLength;
extern BOOL bTxScanCmd;
extern DWORD dwRxBuffMaxSize;
extern LONG lRealY;

/* ---- USB 与时间桩状态 ---- */
static int g_write_returns[8];
static int g_write_count = 0;
static int g_write_calls = 0;
static int g_sleep_calls = 0;

static const unsigned char *g_read_bufs[8];
static int g_read_rcs[8];
static int g_read_count = 0;
static int g_read_calls = 0;

static int g_fast_time = 0;
static long g_fake_sec = 1000;
static int g_usb_closed = 0;
static int g_iface_released = 0;

static void reset_mocks(void) {
    g_write_count = 0;
    g_write_calls = 0;
    g_sleep_calls = 0;
    g_read_count = 0;
    g_read_calls = 0;
    g_fast_time = 0;
    g_fake_sec = 1000;
    g_usb_closed = 0;
    g_iface_released = 0;
}

int __wrap_usb_bulk_write(void *dev, int ep, char *bytes, int size, int timeout) {
    (void)dev;
    (void)ep;
    (void)bytes;
    (void)timeout;
    int idx = g_write_calls++;
    if (idx < g_write_count) {
        int rc = g_write_returns[idx];
        return (rc == 99999) ? size : rc;
    }
    return size;
}

int __wrap_usb_bulk_read(void *dev, int ep, char *bytes, int size, int timeout) {
    (void)dev;
    (void)ep;
    (void)timeout;
    int idx = g_read_calls++;
    if (idx < g_read_count) {
        int rc = g_read_rcs[idx];
        if (rc > 0) {
            int n = rc < size ? rc : size;
            memcpy(bytes, g_read_bufs[idx], (size_t)n);
            return n;
        }
        return rc;
    }
    return 0;
}

void *__wrap_usb_open(void *dev) {
    (void)dev;
    static int dummy_usb;
    return &dummy_usb;
}

int __wrap_usb_close(void *dev) {
    (void)dev;
    g_usb_closed++;
    return 0;
}

int __wrap_usb_claim_interface(void *dev, int iface) {
    (void)dev;
    (void)iface;
    return 0;
}

int __wrap_usb_release_interface(void *dev, int iface) {
    (void)dev;
    (void)iface;
    g_iface_released++;
    return 0;
}

int __wrap_usb_clear_halt(void *dev, unsigned int ep) {
    (void)dev;
    (void)ep;
    return 0;
}

int __wrap_usb_control_msg(void *dev, int reqtype, int req, int val, int idx,
                           char *bytes, int size, int timeout) {
    (void)dev;
    (void)reqtype;
    (void)idx;
    (void)timeout;
    if (bytes && size >= BREQ_GET_LENGTH) {
        memset(bytes, 0, (size_t)size);
        bytes[0] = BREQ_GET_LENGTH;
        bytes[1] = BDESC_TYPE;
        bytes[2] = (char)req;
        bytes[3] = (char)(val & 0xFF);
        bytes[4] = (char)((val >> 8) & 0xFF);
    }
    return size;
}

unsigned int __wrap_sleep(unsigned int seconds) {
    (void)seconds;
    g_sleep_calls++;
    return 0;
}

int __wrap_usleep(unsigned int usec) {
    (void)usec;
    return 0;
}

int __real_gettimeofday(struct timeval *tv, void *tz);
int __wrap_gettimeofday(struct timeval *tv, void *tz) {
    if (g_fast_time) {
        tv->tv_sec = g_fake_sec;
        tv->tv_usec = 0;
        g_fake_sec += 5;
        return 0;
    }
    return __real_gettimeofday(tv, tz);
}

static void init_scanner_fixture(Brother_Scanner *sc, dev_handle *dh) {
    memset(sc, 0, sizeof(*sc));
    memset(dh, 0, sizeof(*dh));
    dh->device = IFTYPE_USB;
    dh->usb = (void *)0x1;
    dh->usb_w_ep = 0x04;
    dh->usb_r_ep = 0x83;
    sc->hScanner = dh;
    sc->modelInf.seriesNo = 1;
    sc->modelInf.index = 0;
    sc->devScanInfo.wColorType = COLOR_TG;
    sc->devScanInfo.wResoType = RES300X300;
    sc->devScanInfo.DeviceScan.wResoX = 300;
    sc->devScanInfo.DeviceScan.wResoY = 300;
    sc->devScanInfo.ScanAreaByte.lWidth = 16;
    sc->devScanInfo.ScanAreaByte.lHeight = 12;
    sc->scanInfo.ScanAreaSize.lWidth = 16;
    sc->scanInfo.ScanAreaSize.lHeight = 12;
    sc->scanInfo.ScanAreaByte.lWidth = 16;
    sc->scanInfo.ScanAreaByte.lHeight = 12;
}

/* ---- P1-02: WriteDeviceData 严格判定负返回与短写 ---- */
static void test_write_device_data(void) {
    Brother_Scanner sc;
    dev_handle dh;
    char cmd[8] = "abcdefg";

    init_scanner_fixture(&sc, &dh);

    /* 1. 完整写入成功 */
    reset_mocks();
    g_write_returns[0] = 7;
    g_write_count = 1;
    assert(WriteDeviceData(&dh, cmd, 7, 1) == 7);
    assert(g_write_calls == 1);

    /* 2. 短写立即返回 -1，不盲目重发 */
    reset_mocks();
    g_write_returns[0] = 3;
    g_write_count = 1;
    assert(WriteDeviceData(&dh, cmd, 7, 1) == -1);
    assert(g_write_calls == 1);

    /* 3. -ENODEV 设备掉线不重试 */
    reset_mocks();
    g_write_returns[0] = -ENODEV;
    g_write_count = 1;
    assert(WriteDeviceData(&dh, cmd, 7, 1) == -ENODEV);
    assert(g_write_calls == 1);

    /* 4. -ETIMEDOUT 瞬态超时允许重试并成功 */
    reset_mocks();
    g_write_returns[0] = -ETIMEDOUT;
    g_write_returns[1] = 7;
    g_write_count = 2;
    assert(WriteDeviceData(&dh, cmd, 7, 1) == 7);
    assert(g_write_calls == 2);

    printf("PASS: test_write_device_data\n");
}

/* ---- P1-02: PageScanStart 拒绝负返回和短写且不白等 3 秒 ---- */
static void test_page_scan_start(void) {
    Brother_Scanner sc;
    dev_handle dh;

    init_scanner_fixture(&sc, &dh);
    sc.scanState.nPageCnt = 1;
    bTxScanCmd = FALSE;
    reset_mocks();
    g_write_returns[0] = -ENODEV;
    g_write_count = 1;
    assert(PageScanStart(&sc) == FALSE);
    assert(g_sleep_calls == 0);

    bTxScanCmd = FALSE;
    reset_mocks();
    g_write_returns[0] = 2; /* 短写 */
    g_write_count = 1;
    assert(PageScanStart(&sc) == FALSE);
    assert(g_sleep_calls == 0);

    bTxScanCmd = FALSE;
    reset_mocks();
    g_write_returns[0] = 99999; /* 精确匹配命令长度 */
    g_write_count = 1;
    assert(PageScanStart(&sc) == TRUE);
    assert(g_sleep_calls == 1);

    /* 第 2 页 ADF 命令短写也必须失败 */
    sc.scanState.nPageCnt = 2;
    reset_mocks();
    g_write_returns[0] = 1;
    g_write_count = 1;
    assert(PageScanStart(&sc) == FALSE);
    assert(g_sleep_calls == 0);

    printf("PASS: test_page_scan_start\n");
}

/* ---- P1-01 & P1-02: QueryScanInfoProc 拒绝写失败和无效 0 分辨率 ---- */
static void test_query_scan_info(void) {
    Brother_Scanner sc;
    dev_handle dh;
    static const unsigned char bad_zero_resp[] = "\x00\x00" "0,0,2,216,1275,297,1754";
    static const unsigned char ok_fb_resp[] = "\x00\x00" "300,300,2,216,2550,297,3508";

    init_scanner_fixture(&sc, &dh);

    /* 1. 写命令失败 -> FALSE */
    reset_mocks();
    g_write_returns[0] = -ENODEV;
    g_write_count = 1;
    assert(QueryScanInfoProc(&sc) == FALSE);

    /* 2. 0 分辨率响应 -> FALSE（确认不再被尾部 bResult = TRUE 覆盖） */
    reset_mocks();
    g_write_returns[0] = 99999;
    g_write_count = 1;
    g_read_bufs[0] = bad_zero_resp;
    g_read_rcs[0] = (int)sizeof(bad_zero_resp) - 1;
    g_read_count = 1;
    assert(QueryScanInfoProc(&sc) == FALSE);

    /* 3. 合法 FlatBed 响应 -> TRUE */
    reset_mocks();
    g_write_returns[0] = 99999;
    g_write_count = 1;
    g_read_bufs[0] = ok_fb_resp;
    g_read_rcs[0] = (int)sizeof(ok_fb_resp) - 1;
    g_read_count = 1;
    assert(QueryScanInfoProc(&sc) == TRUE);
    assert(sc.devScanInfo.wScanSource == MFCSCANSRC_FB);

    printf("PASS: test_query_scan_info\n");
}

/* ---- P0-01: PageScan 遇到 USB 读错/超时必须返回 IO_ERROR，严禁补白或伪造 EOF ---- */
static void setup_pagescan_buffers(Brother_Scanner *sc) {
    dwRxBuffMaxSize = 4096;
    lpRxBuff = calloc(1, dwRxBuffMaxSize);
    lpRxTempBuff = calloc(1, dwRxBuffMaxSize);
    lpFwTempBuff = calloc(1, 4096);
    assert(lpRxBuff && lpRxTempBuff && lpFwTempBuff);
    dwRxTempBuffLength = 0;
    FwTempBuffLength = 0;
    sc->scanState.bScanning = TRUE;
    sc->scanState.bEOF = FALSE;
    sc->scanState.bCanceled = FALSE;
    sc->scanState.bReadbufEnd = FALSE;
    sc->scanState.nReadErr = 0;
    sc->scanState.iProcessEnd = 0;
}

static void free_pagescan_buffers(void) {
    free(lpRxBuff); lpRxBuff = NULL;
    free(lpRxTempBuff); lpRxTempBuff = NULL;
    free(lpFwTempBuff); lpFwTempBuff = NULL;
    dwRxTempBuffLength = 0;
    FwTempBuffLength = 0;
}

static void test_pagescan_usb_errors(void) {
    Brother_Scanner sc;
    dev_handle dh;
    char outbuf[4096];
    int outlen = 0;
    static const unsigned char eof_only[] = { 0x80 };

    /* 1. 首个包即发生 USB 读取错误 (rc < 0) -> SANE_STATUS_IO_ERROR，无补白 */
    init_scanner_fixture(&sc, &dh);
    setup_pagescan_buffers(&sc);
    lRealY = 0;
    reset_mocks();
    g_read_rcs[0] = -EIO;
    g_read_count = 1;
    outlen = 123;
    assert(PageScan(&sc, outbuf, sizeof(outbuf), &outlen) == SANE_STATUS_IO_ERROR);
    assert(outlen == 0);
    assert(lRealY == 0);
    free_pagescan_buffers();

    /* 2. 首个包超时 (rc == 0) -> SANE_STATUS_IO_ERROR，无补白 */
    init_scanner_fixture(&sc, &dh);
    setup_pagescan_buffers(&sc);
    lRealY = 0;
    reset_mocks();
    g_fast_time = 1;
    g_read_rcs[0] = 0;
    g_read_count = 1;
    outlen = 123;
    assert(PageScan(&sc, outbuf, sizeof(outbuf), &outlen) == SANE_STATUS_IO_ERROR);
    assert(outlen == 0);
    assert(lRealY == 0);
    free_pagescan_buffers();

    /* 3. 已收到部分图像行 (lRealY=6/12) 后发生 USB 错误 -> SANE_STATUS_IO_ERROR，绝不补白到 12 行 */
    init_scanner_fixture(&sc, &dh);
    setup_pagescan_buffers(&sc);
    lRealY = 6;
    reset_mocks();
    g_read_rcs[0] = -EIO;
    g_read_count = 1;
    outlen = 123;
    assert(PageScan(&sc, outbuf, sizeof(outbuf), &outlen) == SANE_STATUS_IO_ERROR);
    assert(outlen == 0);
    assert(lRealY == 6);
    free_pagescan_buffers();

    /* 4. 已收到部分图像行 (lRealY=6/12) 后读超时 -> SANE_STATUS_IO_ERROR，绝不补白 */
    init_scanner_fixture(&sc, &dh);
    setup_pagescan_buffers(&sc);
    lRealY = 6;
    reset_mocks();
    g_fast_time = 1;
    g_read_rcs[0] = 0;
    g_read_count = 1;
    outlen = 123;
    assert(PageScan(&sc, outbuf, sizeof(outbuf), &outlen) == SANE_STATUS_IO_ERROR);
    assert(outlen == 0);
    assert(lRealY == 6);
    free_pagescan_buffers();

    /* 5. 收到 0x80 协议页尾但 0 行图像数据 -> 绝不补白，返回 SANE_STATUS_IO_ERROR */
    init_scanner_fixture(&sc, &dh);
    setup_pagescan_buffers(&sc);
    lRealY = 0;
    reset_mocks();
    g_read_bufs[0] = eof_only;
    g_read_rcs[0] = 1;
    g_read_count = 1;
    assert(PageScan(&sc, outbuf, sizeof(outbuf), &outlen) == SANE_STATUS_IO_ERROR);
    assert(lRealY == 0);
    free_pagescan_buffers();

    /* 6. 正常短纸协议页尾 (nReadErr == 0, lRealY = 10/12) -> 允许补白并最终返回 SANE_STATUS_EOF */
    init_scanner_fixture(&sc, &dh);
    setup_pagescan_buffers(&sc);
    lRealY = 10;
    sc.scanState.iProcessEnd = SCAN_EOF;
    sc.scanState.bReadbufEnd = TRUE;
    sc.scanState.nReadErr = 0;
    reset_mocks();
    assert(PageScan(&sc, outbuf, sizeof(outbuf), &outlen) == SANE_STATUS_GOOD);
    assert(outlen == 2 * 16);
    assert(lRealY == 12);
    assert((unsigned char)outbuf[0] == 0xFF);
    assert(PageScan(&sc, outbuf, sizeof(outbuf), &outlen) == SANE_STATUS_EOF);
    assert(outlen == 0);
    free_pagescan_buffers();

    printf("PASS: test_pagescan_usb_errors\n");
}

/* ---- P1-01: ScanStart 在平板/ADF 来源不匹配时拒绝进稿并关闭 USB ---- */
static void test_source_mismatch(void) {
    Brother_Scanner sc;
    dev_handle dh;
    static const unsigned char adf_resp[] = "\x00\x00" "300,300,1,216,2550,356,4200";
    static const unsigned char fb_resp[] = "\x00\x00" "300,300,2,216,2550,297,3508";
    struct usb_device fake_dev;
    TDevice fake_gdev;

    memset(&fake_dev, 0, sizeof(fake_dev));
    memset(&fake_gdev, 0, sizeof(fake_gdev));
    fake_gdev.pdev = &fake_dev;
    g_pdev = &fake_gdev;

    assert(init_model_info() == TRUE);

    /* 1. 请求平板但设备回报 ADF 有纸 -> SANE_STATUS_INVAL 且已调用 ScanEnd 关闭 USB */
    init_scanner_fixture(&sc, &dh);
    sc.uiSetting.nSrcType = SCANSRC_FB;
    sc.uiSetting.wResoType = RES300X300;
    sc.uiSetting.wColorType = COLOR_TG;
    reset_mocks();
    g_write_returns[0] = 99999;
    g_write_count = 1;
    g_read_rcs[0] = 0; /* OpenDevice 恢复排空读 */
    g_read_bufs[1] = adf_resp;
    g_read_rcs[1] = (int)sizeof(adf_resp) - 1;
    g_read_count = 2;
    assert(ScanStart(&sc) == SANE_STATUS_INVAL);
    assert(g_usb_closed == 1);
    assert(sc.hScanner->usb == NULL);

    /* 2. 请求 ADF 但设备回报 FlatBed (无进稿原稿) -> SANE_STATUS_NO_DOCS 且已关闭 USB */
    init_scanner_fixture(&sc, &dh);
    sc.uiSetting.nSrcType = SCANSRC_ADF;
    sc.uiSetting.wResoType = RES300X300;
    sc.uiSetting.wColorType = COLOR_TG;
    reset_mocks();
    g_write_returns[0] = 99999;
    g_write_count = 1;
    g_read_rcs[0] = 0; /* OpenDevice 恢复排空读 */
    g_read_bufs[1] = fb_resp;
    g_read_rcs[1] = (int)sizeof(fb_resp) - 1;
    g_read_count = 2;
    assert(ScanStart(&sc) == SANE_STATUS_NO_DOCS);
    assert(g_usb_closed == 1);
    assert(sc.hScanner->usb == NULL);

    printf("PASS: test_source_mismatch\n");
}

int main(void) {
    test_write_device_data();
    test_page_scan_start();
    test_query_scan_info();
    test_pagescan_usb_errors();
    test_source_mismatch();
    printf("ALL BRSCAN C TESTS PASSED\n");
    return 0;
}
