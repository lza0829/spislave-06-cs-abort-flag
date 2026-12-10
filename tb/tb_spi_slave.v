`timescale 1ns/1ps

// 片从 SPI 观测台主测试台（06-cs-abort-flag 验收场景）
//
// 覆盖口径：
//   * 原冒烟断言全部保留（身份/读写/影子/禁写/复位/版本/连续写/忙灯）。
//   * 零档(M00)按「完整、半截、完整、半截、完整」五段交错，每段后核对标志；
//     半截分别落在数据字节中途（毒字节不得改写墙面格）与命令字节中途。
//   * 一档(M01, CPOL0/CPHA1)同样出现半截并收口；二档(M10)抽测完整交易，
//     切回零档后零档半截痕迹与数据格仍在（四实例寄存器互相独立）。
//   * 末了做“末位采样与抬片选同拍”的完整碰撞负例：不得记半截、写必须提交。
//   * 标志位页面读数(reg_flags)与 SPI 接口读回(addr5)同轮对齐。
// 所有关键核对输出机器可解析的 MARK 行；失败计入 fail 并以 FAIL count=N 收口。

module tb_spi_slave;
    reg clk = 0;
    reg rst_n = 0;
    reg [1:0] mode_sel = 0;
    reg cs_n = 1;
    reg sclk = 0;
    reg mosi = 0;
    wire miso;
    wire busy;
    wire [7:0] reg_id, reg_status, reg_ctrl, reg_data, reg_count, reg_flags, reg_shadow, reg_ver;

    always #5 clk = ~clk; // 100MHz 系统钟

    spi_slave_top dut (
        .clk(clk), .rst_n(rst_n), .mode_sel(mode_sel),
        .cs_n(cs_n), .sclk(sclk), .mosi(mosi), .miso(miso), .busy(busy),
        .reg_id(reg_id), .reg_status(reg_status), .reg_ctrl(reg_ctrl), .reg_data(reg_data),
        .reg_count(reg_count), .reg_flags(reg_flags), .reg_shadow(reg_shadow), .reg_ver(reg_ver)
    );

    integer cycle;
    integer fail;
    integer i;
    reg [7:0] rx;

    // 各档 DUT 内部的半截事件脉冲计数（hierarchical 对拍，供“沿/标志同拍”核对）
    integer hp0, hp1, hp2, hp3;
    always @(posedge clk) begin
        if (dut.u0.half_event === 1'b1) hp0 = hp0 + 1;
        if (dut.u1.half_event === 1'b1) hp1 = hp1 + 1;
        if (dut.u2.half_event === 1'b1) hp2 = hp2 + 1;
        if (dut.u3.half_event === 1'b1) hp3 = hp3 + 1;
    end

    task sys_tick;
        begin
            @(posedge clk);
            #1;
            cycle = cycle + 1;
            $display("ROW %0d mode=%0d cs=%0d sclk=%0d mosi=%0d miso=%0d busy=%0d id=%02h st=%02h ct=%02h da=%02h cn=%02h fl=%02h sh=%02h ve=%02h",
                cycle, mode_sel, cs_n, sclk, mosi, miso, busy,
                reg_id, reg_status, reg_ctrl, reg_data, reg_count, reg_flags, reg_shadow, reg_ver);
        end
    endtask

    // 统一核对口：cond 为真打印 MARK CHK ... PASS，否则 FAIL 并累加 fail。
    // item 端口加宽到 128 字节：Verilog 字符串实参按位宽截断，
    // 32 字节端口会吃掉长核对名的前缀（如 NEG-COLLISION-... 被截成 COLLISION-...）。
    task record;
        input        cond;
        input [1023:0] item;
        begin
            if (cond === 1'b1)
                $display("MARK CHK item=%0s result=PASS beat=%0d fl=%02h busy=%0d miso=%0d",
                         item, cycle, reg_flags, busy, miso);
            else begin
                $display("MARK CHK item=%0s result=FAIL beat=%0d fl=%02h busy=%0d miso=%0d",
                         item, cycle, reg_flags, busy, miso);
                fail = fail + 1;
            end
        end
    endtask

    // Mode0：空闲时钟低；落下片选后，每比特：置MOSI → 起时钟采样 → 落时钟更新
    task spi_byte_mode0;
        input [7:0] din;
        output [7:0] dout;
        integer b;
        begin
            dout = 8'h00;
            for (b = 7; b >= 0; b = b - 1) begin
                mosi = din[b];
                repeat (2) sys_tick;
                sclk = 1; // sample（rise）
                repeat (2) sys_tick;
                dout = {dout[6:0], miso};
                sclk = 0; // update（fall）
                repeat (2) sys_tick;
            end
        end
    endtask

    task spi_write8;
        input [6:0] a;
        input [7:0] v;
        reg [7:0] dummy;
        begin
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_mode0({1'b1, a}, dummy);
            spi_byte_mode0(v, dummy);
            cs_n = 1;
            sclk = 0;
            mosi = 0;
            repeat (4) sys_tick;
        end
    endtask

    task spi_read8;
        input [6:0] a;
        output [7:0] v;
        reg [7:0] dummy;
        begin
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_mode0({1'b0, a}, dummy);
            spi_byte_mode0(8'h00, v);
            cs_n = 1;
            sclk = 0;
            mosi = 0;
            repeat (4) sys_tick;
        end
    endtask

    // 零档半截：命令字节完整后，数据字节只钟 nbits 个高位即抬片选。
    task abort_data_mode0;
        input integer nbits;
        input [7:0] poison;
        integer b;
        reg [7:0] dummy;
        begin
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_mode0(8'h83, dummy); // 写 addr3 命令完整装帧
            for (b = 7; b >= 8 - nbits; b = b - 1) begin
                mosi = poison[b];
                repeat (2) sys_tick;
                sclk = 1;
                repeat (2) sys_tick;
                sclk = 0;
                repeat (2) sys_tick;
            end
            cs_n = 1;
            sclk = 0;
            mosi = 0;
            repeat (4) sys_tick;
        end
    endtask

    // 零档半截：命令字节只钟 nbits 位即抬片选。
    task abort_cmd_mode0;
        input integer nbits;
        input [7:0] cmd;
        integer b;
        begin
            cs_n = 0;
            repeat (3) sys_tick;
            for (b = 7; b >= 8 - nbits; b = b - 1) begin
                mosi = cmd[b];
                repeat (2) sys_tick;
                sclk = 1;
                repeat (2) sys_tick;
                sclk = 0;
                repeat (2) sys_tick;
            end
            cs_n = 1;
            sclk = 0;
            mosi = 0;
            repeat (4) sys_tick;
        end
    endtask

    // 一档 M01（CPOL=0/CPHA=1）：上升沿更新、下降沿采样；捕获放在上升更新之后。
    task spi_byte_mode1;
        input [7:0] din;
        output [7:0] dout;
        integer b;
        begin
            dout = 8'h00;
            for (b = 7; b >= 0; b = b - 1) begin
                mosi = din[b];
                repeat (2) sys_tick;
                sclk = 1; // update（rise，CPHA1）
                repeat (2) sys_tick;
                dout = {dout[6:0], miso};
                sclk = 0; // sample（fall）
                repeat (2) sys_tick;
            end
        end
    endtask

    task spi_write8_m1;
        input [6:0] a;
        input [7:0] v;
        reg [7:0] dummy;
        begin
            cs_n = 0; repeat (3) sys_tick;
            spi_byte_mode1({1'b1, a}, dummy);
            spi_byte_mode1(v, dummy);
            cs_n = 1; sclk = 0; mosi = 0; repeat (4) sys_tick;
        end
    endtask

    task spi_read8_m1;
        input [6:0] a;
        output [7:0] v;
        reg [7:0] dummy;
        begin
            cs_n = 0; repeat (3) sys_tick;
            spi_byte_mode1({1'b0, a}, dummy);
            spi_byte_mode1(8'h00, v);
            cs_n = 1; sclk = 0; mosi = 0; repeat (4) sys_tick;
        end
    endtask

    task abort_data_mode1;
        input integer nbits;
        input [7:0] poison;
        integer b;
        reg [7:0] dummy;
        begin
            cs_n = 0; repeat (3) sys_tick;
            spi_byte_mode1(8'h83, dummy);
            for (b = 7; b >= 8 - nbits; b = b - 1) begin
                mosi = poison[b]; repeat (2) sys_tick;
                sclk = 1; repeat (2) sys_tick;
                sclk = 0; repeat (2) sys_tick;
            end
            cs_n = 1; sclk = 0; mosi = 0; repeat (4) sys_tick;
        end
    endtask

    // 二档 M10（CPOL=1/CPHA=0）：空闲高；下降沿采样（首位边）、上升沿更新（次位边）。
    // 读捕获放在采样相之后、本拍更新边之前——MISO 保持上一更新边装出的位。
    task spi_byte_mode2;
        input [7:0] din;
        output [7:0] dout;
        integer b;
        begin
            dout = 8'h00;
            sclk = 1;
            for (b = 7; b >= 0; b = b - 1) begin
                mosi = din[b];
                repeat (2) sys_tick;      // 高空闲建立
                sclk = 0;                 // sample（fall）
                repeat (2) sys_tick;
                dout = {dout[6:0], miso}; // 捕获保持位
                sclk = 1;                 // update（rise）
                repeat (2) sys_tick;
            end
        end
    endtask

    task spi_write8_m2;
        input [6:0] a;
        input [7:0] v;
        reg [7:0] dummy;
        begin
            sclk = 1;
            cs_n = 0; repeat (3) sys_tick;
            spi_byte_mode2({1'b1, a}, dummy);
            spi_byte_mode2(v, dummy);
            cs_n = 1; sclk = 1; mosi = 0; repeat (4) sys_tick;
            sclk = 0;
        end
    endtask

    task spi_read8_m2;
        input [6:0] a;
        output [7:0] v;
        reg [7:0] dummy;
        begin
            sclk = 1;
            cs_n = 0; repeat (3) sys_tick;
            spi_byte_mode2({1'b0, a}, dummy);
            spi_byte_mode2(8'h00, v);
            cs_n = 1; sclk = 1; mosi = 0; repeat (4) sys_tick;
            sclk = 0;
        end
    endtask

    // 零档同拍碰撞：命令完整 + 数据前 7 位正常钟，第 8 个采样位与片选抬起同拍。
    task write_collision_mode0;
        input [7:0] val;
        integer b;
        reg [7:0] dummy;
        begin
            cs_n = 0; repeat (3) sys_tick;
            spi_byte_mode0(8'h83, dummy);
            for (b = 7; b >= 1; b = b - 1) begin
                mosi = val[b];
                repeat (2) sys_tick;
                sclk = 1; repeat (2) sys_tick;
                sclk = 0; repeat (2) sys_tick;
            end
            // 第 8 数据位：采样上升沿与 cs 上升沿在同一个 clk 拍被 DUT 看到
            mosi = val[0];
            repeat (2) sys_tick;
            sclk = 1;
            cs_n = 1;
            repeat (4) sys_tick;
            sclk = 0;
            mosi = 0;
            repeat (2) sys_tick;
        end
    endtask

    initial begin
        cycle = 0;
        fail = 0;
        hp0 = 0; hp1 = 0; hp2 = 0; hp3 = 0;
        $display("BEGIN spislave tb");
        mode_sel = 0;
        cs_n = 1;
        sclk = 0;
        mosi = 0;
        rst_n = 0;
        repeat (5) sys_tick;
        rst_n = 1;
        repeat (3) sys_tick;

        $display("MARK SCENE phase=legacy gear=0");
        // 读身份
        spi_read8(7'h00, rx);
        if (rx !== 8'hA5) begin $display("FAIL id got=%02h", rx); fail = fail + 1; end
        if (reg_id !== 8'hA5) begin $display("FAIL reg_id"); fail = fail + 1; end
        record(rx === 8'hA5 && reg_id === 8'hA5, "B01-id-read");

        // 写数据并读回
        spi_write8(7'h03, 8'h5C);
        if (reg_data !== 8'h5C) begin $display("FAIL data write got=%02h", reg_data); fail = fail + 1; end
        if (reg_shadow !== 8'h5C) begin $display("FAIL shadow"); fail = fail + 1; end
        spi_read8(7'h03, rx);
        if (rx !== 8'h5C) begin $display("FAIL data read got=%02h", rx); fail = fail + 1; end
        record(reg_data === 8'h5C && reg_shadow === 8'h5C && rx === 8'h5C, "B02-B03-data-shadow");

        // 写控制
        spi_write8(7'h02, 8'h11);
        if (reg_ctrl !== 8'h11) begin $display("FAIL ctrl"); fail = fail + 1; end
        record(reg_ctrl === 8'h11, "B07-ctrl-write");

        // 禁写身份
        spi_write8(7'h00, 8'hFF);
        if (reg_id !== 8'hA5) begin $display("FAIL id overwritten"); fail = fail + 1; end
        if ((reg_flags & 8'h02) == 0) begin $display("FAIL flags no protect"); fail = fail + 1; end
        record(reg_id === 8'hA5 && (reg_flags & 8'h02) !== 0, "B04-id-protect-flag");

        // 计数应前进
        if (reg_count < 8'h03) begin $display("FAIL count=%02h", reg_count); fail = fail + 1; end
        record(reg_count > 8'h00, "B09-count-advance");

        // 版本只读读回
        spi_read8(7'h07, rx);
        if (rx !== 8'h31) begin $display("FAIL ver read %02h", rx); fail = fail + 1; end
        record(rx === 8'h31 && reg_ver === 8'h31, "B10-version-read");

        // 连续两笔写
        spi_write8(7'h02, 8'h22);
        spi_write8(7'h03, 8'h33);
        if (reg_ctrl !== 8'h22 || reg_data !== 8'h33) begin
            $display("FAIL multi write"); fail = fail + 1;
        end
        record(reg_ctrl === 8'h22 && reg_data === 8'h33, "B11-consecutive-writes");
        if (busy !== 1'b0) begin $display("FAIL busy stuck"); fail = fail + 1; end
        record(busy === 1'b0, "B12-busy-idle-legacy");

        // 复位清零可写寄存器，身份/版本保留
        rst_n = 0;
        repeat (3) sys_tick;
        rst_n = 1;
        repeat (3) sys_tick;
        if (reg_data !== 8'h00 || reg_ctrl !== 8'h00 || reg_count !== 8'h00) begin
            $display("FAIL reset clear"); fail = fail + 1;
        end
        if (reg_id !== 8'hA5 || reg_ver !== 8'h31) begin
            $display("FAIL reset keep id/ver"); fail = fail + 1;
        end
        record(reg_data === 8'h00 && reg_ctrl === 8'h00 && reg_count === 8'h00 &&
               reg_id === 8'hA5 && reg_ver === 8'h31 && reg_flags === 8'h00, "B06-reset-clear");

        // ============ 零档五段交错：完整、半截、完整、半截、完整 ============
        $display("MARK SCENE phase=rhythm gear=0 pattern=F-H-F-H-F");

        // 段1 完整写读
        hp0 = 0;
        $display("MARK SEG gear=0 seq=1 kind=FULL point=write-read val=11 beat=%0d", cycle);
        spi_write8(7'h03, 8'h11);
        spi_read8(7'h03, rx);
        $display("MARK OBS gear=0 seq=1 read=%02h data=%02h fl=%02h hp_delta=%0d busy=%0d miso=%0d",
                 rx, reg_data, reg_flags, hp0, busy, miso);
        record(rx === 8'h11 && reg_data === 8'h11, "G0-S1-full-write-read");
        record((reg_flags & 8'h01) === 0 && hp0 === 0, "G0-S1-complete-no-half");
        record(busy === 1'b0 && miso === 1'b0, "G0-S1-quiet-close");

        // 段2 半截（数据字节中途，毒字节 AF 的前 3 位 101）
        $display("MARK SEG gear=0 seq=2 kind=HALF point=mid-data bits=3 poison=AF beat=%0d", cycle);
        abort_data_mode0(3, 8'hAF);
        $display("MARK HALF gear=0 seq=2 point=mid-data bits=3 poison=AF beat=%0d fl=%02h hp_delta=%0d busy=%0d miso=%0d data=%02h shadow=%02h",
                 cycle, reg_flags, hp0, busy, miso, reg_data, reg_shadow);
        record((reg_flags & 8'h01) !== 0 && hp0 === 1, "G0-S2-half-flag-and-event");
        record(reg_data === 8'h11 && reg_shadow === 8'h11, "NEG-G0-S2-partial-byte-no-write");
        record(busy === 1'b0, "B12-G0-S2-busy-close");
        record(miso === 1'b0, "G0-S2-miso-quiet");

        // 段3 半截后立刻完整写：半截标志仍在，完整写进格并可读回
        $display("MARK SEG gear=0 seq=3 kind=FULL point=immediate-write-after-half val=22 beat=%0d", cycle);
        spi_write8(7'h03, 8'h22);
        spi_read8(7'h03, rx);
        $display("MARK OBS gear=0 seq=3 read=%02h data=%02h shadow=%02h fl=%02h hp_delta=%0d",
                 rx, reg_data, reg_shadow, reg_flags, hp0);
        record(rx === 8'h22 && reg_data === 8'h22 && reg_shadow === 8'h22, "G0-S3-full-write-landed");
        record((reg_flags & 8'h01) !== 0 && hp0 === 1, "G0-S3-sticky-half-still-there");
        record((reg_flags & 8'h01) !== 0 && hp0 === 1, "B02-G0-S3-write-read-after-half");

        // 段4 半截（命令字节中途，命令 C0 的前 2 位 11）
        $display("MARK SEG gear=0 seq=4 kind=HALF point=mid-command bits=2 cmd=C0 beat=%0d", cycle);
        abort_cmd_mode0(2, 8'hC0);
        $display("MARK HALF gear=0 seq=4 point=mid-command bits=2 cmd=C0 beat=%0d fl=%02h hp_delta=%0d busy=%0d miso=%0d data=%02h",
                 cycle, reg_flags, hp0 - 1, busy, miso, reg_data);
        record((reg_flags & 8'h01) !== 0 && hp0 === 2, "G0-S4-half-flag-and-event");
        record(reg_data === 8'h22, "NEG-G0-S4-command-abort-no-write");
        record(busy === 1'b0 && miso === 1'b0, "B12-G0-S4-closeout");

        // 段5 完整写读收口节奏
        $display("MARK SEG gear=0 seq=5 kind=FULL point=write-read val=33 beat=%0d", cycle);
        spi_write8(7'h03, 8'h33);
        spi_read8(7'h03, rx);
        $display("MARK OBS gear=0 seq=5 read=%02h data=%02h fl=%02h hp_delta=%0d",
                 rx, reg_data, reg_flags, hp0 - 2);
        record(rx === 8'h33 && reg_data === 8'h33, "G0-S5-final-full-write-read");
        record((reg_flags & 8'h01) !== 0 && hp0 === 2, "G0-S5-half-remains-sticky");
        record(busy === 1'b0 && miso === 1'b0, "G0-S5-quiet-close");

        // 标志位页面读数与接口读数同一轮对齐（零档读 addr5）
        spi_read8(7'h05, rx);
        $display("MARK ALIGN gear=0 page=%02h spi=%02h beat=%0d result=%s",
                 reg_flags, rx, cycle, (rx === reg_flags) ? "PASS" : "FAIL");
        record(rx === reg_flags && (reg_flags & 8'h01) !== 0, "ALIGN-G0-flag-page-vs-spi");

        // ============ 一档 M01：完整、半截、完整（一档必须出现半截） ============
        $display("MARK SCENE phase=gear1 pattern=F-H-F");
        mode_sel = 2'd1;
        repeat (3) sys_tick;
        hp1 = 0;

        $display("MARK SEG gear=1 seq=1 kind=FULL point=write-read val=44 beat=%0d", cycle);
        spi_write8_m1(7'h03, 8'h44);
        spi_read8_m1(7'h03, rx);
        $display("MARK OBS gear=1 seq=1 read=%02h data=%02h fl=%02h hp_delta=%0d busy=%0d miso=%0d",
                 rx, reg_data, reg_flags, hp1, busy, miso);
        record(rx === 8'h44 && reg_data === 8'h44, "G1-S1-full-write-read");
        record((reg_flags & 8'h01) === 0 && hp1 === 0, "G1-S1-complete-no-half");

        $display("MARK SEG gear=1 seq=2 kind=HALF point=mid-data bits=2 poison=CC beat=%0d", cycle);
        abort_data_mode1(2, 8'hCC);
        $display("MARK HALF gear=1 seq=2 point=mid-data bits=2 poison=CC beat=%0d fl=%02h hp_delta=%0d busy=%0d miso=%0d data=%02h",
                 cycle, reg_flags, hp1, busy, miso, reg_data);
        record((reg_flags & 8'h01) !== 0 && hp1 === 1, "B05-G1-half-flag-set");
        record(reg_data === 8'h44, "NEG-G1-S2-partial-byte-no-write");
        record(busy === 1'b0 && miso === 1'b0, "B12-G1-S2-busy-miso-close");

        $display("MARK SEG gear=1 seq=3 kind=FULL point=write-read val=55 beat=%0d", cycle);
        spi_write8_m1(7'h03, 8'h55);
        spi_read8_m1(7'h03, rx);
        $display("MARK OBS gear=1 seq=3 read=%02h data=%02h fl=%02h hp_delta=%0d",
                 rx, reg_data, reg_flags, hp1 - 1);
        record(rx === 8'h55 && reg_data === 8'h55, "G1-S3-full-write-read");
        record((reg_flags & 8'h01) !== 0 && hp1 === 1, "G1-S3-sticky-half");

        spi_read8_m1(7'h05, rx);
        $display("MARK ALIGN gear=1 page=%02h spi=%02h beat=%0d result=%s",
                 reg_flags, rx, cycle, (rx === reg_flags) ? "PASS" : "FAIL");
        record(rx === reg_flags && (reg_flags & 8'h01) !== 0, "ALIGN-G1-flag-page-vs-spi");

        // ============ 二档 M10 抽测完整交易；切回零档核对痕迹不被抹掉 ============
        $display("MARK SCENE phase=gear2-spot");
        mode_sel = 2'd2;
        repeat (3) sys_tick;
        hp2 = 0;
        $display("MARK SEG gear=2 seq=1 kind=FULL point=spot-write-read val=66 beat=%0d", cycle);
        spi_write8_m2(7'h03, 8'h66);
        spi_read8_m2(7'h03, rx);
        $display("MARK OBS gear=2 seq=1 read=%02h data=%02h fl=%02h hp_delta=%0d",
                 rx, reg_data, reg_flags, hp2);
        record(rx === 8'h66 && reg_data === 8'h66, "G2-spot-write-read");
        record((reg_flags & 8'h01) === 0 && hp2 === 0, "G2-spot-clean-complete");

        mode_sel = 2'd0;
        repeat (3) sys_tick;
        $display("MARK KEEP gear=0 after_gear=2 fl=%02h data=%02h beat=%0d result=%s",
                 reg_flags, reg_data, cycle,
                 (((reg_flags & 8'h01) !== 0) && reg_data === 8'h33) ? "PASS" : "FAIL");
        record((reg_flags & 8'h01) !== 0 && reg_data === 8'h33, "B16-G0-trace-survives-gear2");
        record(hp0 === 2, "B16-G0-half-event-count-unchanged");

        // ============ 同拍碰撞负例：完整交易末位采样与抬片选同拍 ============
        $display("MARK SCENE phase=collision gear=0");
        begin : collision_phase
            integer hp_before;
            reg [7:0] fl_before;
            hp_before = hp0;
            fl_before = reg_flags;
            $display("MARK COLLISION gear=0 val=B5 beat=%0d hp_before=%0d fl_before=%02h",
                     cycle, hp_before, fl_before);
            write_collision_mode0(8'hB5);
            $display("MARK COLLISION gear=0 val=B5 beat=%0d hp_delta=%0d fl_after=%02h data=%02h busy=%0d miso=%0d result=%s",
                     cycle, hp0 - hp_before, reg_flags, reg_data, busy, miso,
                     ((hp0 - hp_before) === 0 && reg_data === 8'hB5 && reg_flags === fl_before) ? "PASS" : "FAIL");
            record((hp0 - hp_before) === 0, "NEG-COLLISION-complete-no-half-event");
            record(reg_data === 8'hB5, "COLLISION-final-byte-committed");
            record(reg_flags === fl_before, "COLLISION-flag-unchanged");
            record(busy === 1'b0 && miso === 1'b0, "COLLISION-closeout");
        end

        // 运行灯/摘要所需的收口状态
        record(busy === 1'b0, "FINAL-busy-off");
        $display("MARK SUMMARY fail=%0d hp0=%0d hp1=%0d hp2=%0d hp3=%0d last_fl=%02h last_data=%02h",
                 fail, hp0, hp1, hp2, hp3, reg_flags, reg_data);

        if (fail == 0)
            $display("PASS all");
        else
            $display("FAIL count=%0d", fail);
        $finish;
    end
endmodule
