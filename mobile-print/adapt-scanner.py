"""仅针对固定的 brscan 源码，生成 DCP-7040 单型号后端并修补 USB 传输与原稿来源缺陷。"""
from pathlib import Path


def replace_once(data, before, after, expected=1):
    if data.count(before) != expected:
        raise ValueError(f'扫描后端源码与预期不一致，期望 {expected} 处但找到 {data.count(before)} 处：{before!r}')
    return data.replace(before, after)


def adapt(root):
    lib = root / 'libsane-brother'

    # 1. brother.h: 在 TScanState 增加 nReadErr，区分正常协议页尾与 USB 读错/超时（P0-01）。
    hdr = lib / 'brother.h'
    hdata = hdr.read_bytes()
    hdata = replace_once(
        hdata,
        b'  BOOL           bReadbufEnd;  /* Read buffer Receive End */\n',
        b'  BOOL           bReadbufEnd;  /* Read buffer Receive End */\n'
        b'  int            nReadErr;     /* 0=ok, <0=USB error, >0=timeout */\n',
    )
    hdr.write_bytes(hdata)

    # 2. brother_devaccs.c: 不解绑打印接口 0，严格判定 USB 短写与负返回（P1-02）。
    dev = lib / 'brother_devaccs.c'
    data = dev.read_bytes()
    start = data.index(b'  /* Detach the kernel usblp')
    end = data.index(b'  in_ep = this->hScanner->usb_r_ep;', start)
    # 不解绑打印接口 0，不向复合设备发 SET_CONFIGURATION。仅复位已独占的扫描端点。
    data = data[:start] + b'  errornum = 0;\n' + data[end:]
    data = replace_once(data, b'in_ep = 0x85;', b'in_ep = 0x83;')
    data = replace_once(
        data,
        b'\tfor (i = 0; i < RETRY_CNT;i++) {\n'
        b'\t    nResultSize = usb_bulk_write(hScanner->usb,\n'
        b'\t\t\t\t\t nEndPoint,\n'
        b'\t\t\t\t\t lpTxBuffer,\n'
        b'\t\t\t\t\t nWriteSize,\n'
        b'\t\t\t\t\t 2000);\n'
        b'\t    if ( nResultSize >= 0) break;\n'
        b'\t}\n',
        b'\tfor (i = 0; i < RETRY_CNT; i++) {\n'
        b'\t    nResultSize = usb_bulk_write(hScanner->usb,\n'
        b'\t\t\t\t\t nEndPoint,\n'
        b'\t\t\t\t\t lpTxBuffer,\n'
        b'\t\t\t\t\t nWriteSize,\n'
        b'\t\t\t\t\t 2000);\n'
        b'\t    if (nResultSize == nWriteSize) break;\n'
        b'\t    if (nResultSize >= 0) {\n'
        b'\t        WriteLog("WriteDeviceData: short write ep=0x%02x requested=%d returned=%d", nEndPoint, nWriteSize, nResultSize);\n'
        b'\t        nResultSize = -1;\n'
        b'\t        break;\n'
        b'\t    }\n'
        b'\t    if (nResultSize != -EAGAIN && nResultSize != -ETIMEDOUT && nResultSize != -EINTR) {\n'
        b'\t        break;\n'
        b'\t    }\n'
        b'\t}\n',
    )
    dev.write_bytes(data)

    # 3. brother_devinfo.c: 校验 Q/I 命令写回长度与读回长度，并移除覆盖失败标志的 bResult = TRUE（P1-01/P1-02）。
    info = lib / 'brother_devinfo.c'
    idata = info.read_bytes()
    idata = replace_once(
        idata,
        b'\tWriteDeviceCommand( this->hScanner, MFCMD_QUERYDEVINFO, strlen( MFCMD_QUERYDEVINFO ),this->modelInf.seriesNo  );\n',
        b'\tif (WriteDeviceCommand( this->hScanner, MFCMD_QUERYDEVINFO, strlen( MFCMD_QUERYDEVINFO ), this->modelInf.seriesNo ) != (int)strlen( MFCMD_QUERYDEVINFO ))\n'
        b'\t\treturn FALSE;\n',
    )
    idata = replace_once(
        idata,
        b'\tif (ReadNonFixedData( this->hScanner, pReadBuf, nReadSize + 0x100, dwQcmdTimeOut,this->modelInf.seriesNo )){\n',
        b'\tif (ReadNonFixedData( this->hScanner, pReadBuf, nReadSize + 0x100, dwQcmdTimeOut, this->modelInf.seriesNo ) >= 16){\n',
    )
    idata = replace_once(
        idata,
        b'\tWriteDeviceCommand( this->hScanner, szCmdStr, CmdLength, this->modelInf.seriesNo );\n',
        b'\tif (WriteDeviceCommand( this->hScanner, szCmdStr, CmdLength, this->modelInf.seriesNo ) != CmdLength)\n'
        b'\t\treturn FALSE;\n',
    )
    idata = replace_once(
        idata,
        b'\t\t// Get information of Max width with FlatBed(unit of 0.1mm)\n'
        b'\t\tthis->devScanInfo.dwMaxScanHeight = StrToWord( GetToken( &lpDataBuff ) ) * 10;\n'
        b'\t\tthis->devScanInfo.dwMaxScanRaster = ( StrToWord( GetToken( &lpDataBuff ) ) ) / timesY;\n\n'
        b'\t\tbResult = TRUE;\n',
        b'\t\t// Get information of Max width with FlatBed(unit of 0.1mm)\n'
        b'\t\tthis->devScanInfo.dwMaxScanHeight = StrToWord( GetToken( &lpDataBuff ) ) * 10;\n'
        b'\t\tthis->devScanInfo.dwMaxScanRaster = ( StrToWord( GetToken( &lpDataBuff ) ) ) / timesY;\n',
    )
    info.write_bytes(idata)

    # 4. brother.c 与 brother_scanner.c: 先声明接口 1，再做原稿来源核验、严格命令写入与真实 USB 错误传播。
    for name in ('brother.c', 'brother_scanner.c'):
        path = lib / name
        data = path.read_bytes()
        call = b'usb_set_configuration_or_reset_toggle(this, 1);'
        data = replace_once(data, call, b'/* DCP-7040: claim scanner interface first. */')
        claim = data.index(b'if (usb_claim_interface(this->hScanner->usb, 1))')
        end = data.index(b';', claim) + 1
        data = data[:end] + b'\n\t' + call + data[end:]
        if name == 'brother_scanner.c':
            data = replace_once(
                data,
                b'#include <dlfcn.h>\n',
                b'#include <dlfcn.h>\n#include <stdio.h>\n',
            )
            start = data.index(b'nEndPoint = 0x84;', data.index(b'int nEndPoint,i;'))
            end = data.index(b'if (gettimeofday', start)
            data = data[:start] + b'nEndPoint = this->hScanner->usb_r_ep;\n\t' + data[end:]
            # 每页开始重置 nReadErr
            data = replace_once(
                data,
                b'\tthis->scanState.bReadbufEnd=FALSE;\n',
                b'\tthis->scanState.bReadbufEnd=FALSE;\n\tthis->scanState.nReadErr=0;\n',
            )
            # P1-01: QueryScannerInfo 失败返回 IO_ERROR；核验设备反馈来源与用户请求来源一致，防止平板/ADF 误进稿
            data = replace_once(
                data,
                b'\t\tbResult = QueryScannerInfo( this );\n'
                b'\t\tif (!bResult)\n'
                b'\t\t\treturn SANE_STATUS_INVAL;\n',
                b'\t\tbResult = QueryScannerInfo( this );\n'
                b'\t\tif (!bResult) {\n'
                b'\t\t\tScanEnd( this );\n'
                b'\t\t\treturn SANE_STATUS_IO_ERROR;\n'
                b'\t\t}\n'
                b'\t\tif (this->uiSetting.nSrcType == SCANSRC_ADF &&\n'
                b'\t\t    this->devScanInfo.wScanSource == MFCSCANSRC_FB) {\n'
                b'\t\t\tfprintf(stderr, "ty-brscan: source mismatch: requested ADF but no document in ADF\\n");\n'
                b'\t\t\tScanEnd( this );\n'
                b'\t\t\treturn SANE_STATUS_NO_DOCS;\n'
                b'\t\t}\n'
                b'\t\tif (this->uiSetting.nSrcType == SCANSRC_FB &&\n'
                b'\t\t    (this->devScanInfo.wScanSource == MFCSCANSRC_ADF ||\n'
                b'\t\t     this->devScanInfo.wScanSource == MFCSCANSRC_ADF_DUP)) {\n'
                b'\t\t\tfprintf(stderr, "ty-brscan: source mismatch: requested FlatBed but ADF has paper\\n");\n'
                b'\t\t\tScanEnd( this );\n'
                b'\t\t\treturn SANE_STATUS_INVAL;\n'
                b'\t\t}\n',
            )
            # P1-02: PageScanStart 失败返回 IO_ERROR 并释放设备
            data = replace_once(
                data,
                b'\t\tif (!PageScanStart( this )) {\n'
                b'\t\t\tScanEnd( this);\n'
                b'\t\t\treturn SANE_STATUS_INVAL;\n'
                b'\t\t}\n',
                b'\t\tif (!PageScanStart( this )) {\n'
                b'\t\t\tScanEnd( this );\n'
                b'\t\t\treturn SANE_STATUS_IO_ERROR;\n'
                b'\t\t}\n',
            )
            data = replace_once(
                data,
                b'\t\t\tif (!PageScanStart( this )) {\n'
                b'\t\t\t\treturn SANE_STATUS_INVAL;\n'
                b'\t\t\t}\n',
                b'\t\t\tif (!PageScanStart( this )) {\n'
                b'\t\t\t\tScanEnd( this );\n'
                b'\t\t\t\treturn SANE_STATUS_IO_ERROR;\n'
                b'\t\t\t}\n',
            )
            # P1-02: WriteDeviceCommand 必须完整写入全部命令字节才视为成功
            data = replace_once(
                data,
                b'\t\t\tnCmdStrLen = MakeupScanStartCmd( this, szCmdStr );\n'
                b'\t\t\tif (WriteDeviceCommand( this->hScanner, szCmdStr, nCmdStrLen, this->modelInf.seriesNo ))\n'
                b'\t\t\t\trc=TRUE;\n\n'
                b'\t\t\tsleep(3);\n',
                b'\t\t\tnCmdStrLen = MakeupScanStartCmd( this, szCmdStr );\n'
                b'\t\t\tif (nCmdStrLen > 0 && WriteDeviceCommand( this->hScanner, szCmdStr, nCmdStrLen, this->modelInf.seriesNo ) == nCmdStrLen) {\n'
                b'\t\t\t\trc = TRUE;\n'
                b'\t\t\t\tsleep(3);\n'
                b'\t\t\t}\n',
            )
            data = replace_once(
                data,
                b'\t\tif (WriteDeviceCommand( this->hScanner, MFCMD_SCANNEXTPAGE, strlen( MFCMD_SCANNEXTPAGE ), this->modelInf.seriesNo))\n'
                b'\t\t\trc = TRUE;\n\n'
                b'\t\tsleep(3);\n',
                b'\t\tint nNextLen = (int)strlen( MFCMD_SCANNEXTPAGE );\n'
                b'\t\tif (WriteDeviceCommand( this->hScanner, MFCMD_SCANNEXTPAGE, nNextLen, this->modelInf.seriesNo ) == nNextLen) {\n'
                b'\t\t\trc = TRUE;\n'
                b'\t\t\tsleep(3);\n'
                b'\t\t}\n',
            )
            # P0-01: 记录真实 USB 读错/超时，绝不转换为 SCAN_EOF 或补白交付
            data = replace_once(
                data,
                b'\t\t\t\tthis->scanState.bReadbufEnd = TRUE;\n'
                b'\t\t\t\tWriteLog( "  bReadbufEnd =TRUE (rc=%d from ReadNonFixedData)", rc );\n',
                b'\t\t\t\tthis->scanState.bReadbufEnd = TRUE;\n'
                b'\t\t\t\tthis->scanState.nReadErr = (rc < 0) ? -1 : 1;\n'
                b'\t\t\t\tWriteLog( "  bReadbufEnd =TRUE (rc=%d from ReadNonFixedData, nReadErr=%d)", rc, this->scanState.nReadErr );\n',
            )
            data = replace_once(
                data,
                b'\tif (nAnswer == SCAN_GOOD && lRealY > 0 &&\n'
                b'\t    (lRealY >= this->scanInfo.ScanAreaSize.lHeight ||\n'
                b'\t     this->scanState.bReadbufEnd)) {\n'
                b'\t\tWriteLog("  brscan4: forcing EOF fallback (lRealY=%ld / lHeight=%ld, bReadbufEnd=%d)",\n'
                b'\t\t\t(long)lRealY, (long)this->scanInfo.ScanAreaSize.lHeight,\n'
                b'\t\t\tthis->scanState.bReadbufEnd ? 1 : 0);\n'
                b'\t\tthis->scanState.bReadbufEnd = TRUE;\n'
                b'\t\tnAnswer = SCAN_EOF;\n'
                b'\t} else if (nAnswer == SCAN_GOOD && lRealY == 0 &&\n'
                b'\t           this->scanState.bReadbufEnd) {\n'
                b'\t\tWriteLog("  brscan4: scanner sent no data, reporting SCAN_SERVICE_ERR");\n'
                b'\t\tnAnswer = SCAN_SERVICE_ERR;\n'
                b'\t}\n',
                b'\tif (this->scanState.nReadErr != 0 &&\n'
                b'\t    nAnswer != SCAN_EOF && nAnswer != SCAN_MPS &&\n'
                b'\t    nAnswer != SCAN_NODOC && nAnswer != SCAN_DOCJAM &&\n'
                b'\t    nAnswer != SCAN_COVER_OPEN && nAnswer != SCAN_CANCEL) {\n'
                b'\t\tWriteLog("  PageScan: USB read error/timeout without EOF (nReadErr=%d, lRealY=%ld)",\n'
                b'\t\t\tthis->scanState.nReadErr, (long)lRealY);\n'
                b'\t\tnAnswer = SCAN_SERVICE_ERR;\n'
                b'\t\tthis->scanState.iProcessEnd = SCAN_SERVICE_ERR;\n'
                b'\t} else if (nAnswer == SCAN_GOOD && lRealY > 0 &&\n'
                b'\t           lRealY >= this->scanInfo.ScanAreaSize.lHeight) {\n'
                b'\t\tWriteLog("  PageScan: full height reached (lRealY=%ld / lHeight=%ld)",\n'
                b'\t\t\t(long)lRealY, (long)this->scanInfo.ScanAreaSize.lHeight);\n'
                b'\t\tthis->scanState.bReadbufEnd = TRUE;\n'
                b'\t\tnAnswer = SCAN_EOF;\n'
                b'\t} else if (nAnswer == SCAN_GOOD && lRealY == 0 &&\n'
                b'\t           this->scanState.bReadbufEnd) {\n'
                b'\t\tWriteLog("  PageScan: scanner sent no data, reporting SCAN_SERVICE_ERR");\n'
                b'\t\tnAnswer = SCAN_SERVICE_ERR;\n'
                b'\t\tthis->scanState.iProcessEnd = SCAN_SERVICE_ERR;\n'
                b'\t}\n',
            )
            data = replace_once(
                data,
                b'\telse { // wData == 0\n'
                b'\t\tif (FwTempBuffLength == 0 && dwRxTempBuffLength == 0) {\n'
                b'\t\t\tnAnswer = SCAN_EOF;\n'
                b'\t\t\tWriteLog( "<<<<< PageScan [Read Error End]  <<<<<" );\n'
                b'\t\t}\n'
                b'\t}\n',
                b'\telse { // wData == 0\n'
                b'\t\tif (this->scanState.nReadErr != 0 || (FwTempBuffLength == 0 && dwRxTempBuffLength == 0)) {\n'
                b'\t\t\tnAnswer = SCAN_SERVICE_ERR;\n'
                b'\t\t\tthis->scanState.iProcessEnd = SCAN_SERVICE_ERR;\n'
                b'\t\t\tWriteLog( "<<<<< PageScan [Read Error End: nReadErr=%d]  <<<<<", this->scanState.nReadErr );\n'
                b'\t\t}\n'
                b'\t}\n',
                expected=2,
            )
            data = replace_once(
                data,
                b'\t\t\t// clear the rest area to white ,if the size of received data is less than the specified size \n'
                b'\t\t\tif( lRealY < this->scanInfo.ScanAreaSize.lHeight ){\n',
                b'\t\t\t// Only pad short page after protocol EOF with valid rows and no USB read error.\n'
                b'\t\t\tif( this->scanState.nReadErr == 0 && lRealY > 0 && lRealY < this->scanInfo.ScanAreaSize.lHeight ){\n',
            )
            data = replace_once(
                data,
                b'\t\tcase SCAN_SERVICE_ERR:\n'
                b'\t\t\trc = SANE_STATUS_IO_ERROR;\n'
                b'\t\t\tbreak;\n',
                b'\t\tcase SCAN_SERVICE_ERR:\n'
                b'\t\t\tthis->scanState.bScanning = FALSE;\n'
                b'\t\t\t*lpFwLen = 0;\n'
                b'\t\t\trc = SANE_STATUS_IO_ERROR;\n'
                b'\t\t\tbreak;\n',
                expected=2,
            )
        path.write_bytes(data)

    ini = root / 'data/Brsane.ini'
    rest = ini.read_text().split('[ModelTypeName]', 1)[1]
    # brscan3 的机型记录：通用 RGB、DCP、批量读 0x83、写 0x04。
    ini.write_text('[Support Model]\n0x01e9,1,2,"DCP-7040",131,4\n\n[ModelTypeName]' + rest)


if __name__ == '__main__':
    adapt(Path.cwd())

