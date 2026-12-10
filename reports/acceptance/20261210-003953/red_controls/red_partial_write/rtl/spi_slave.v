// SPI 从设备（系统时钟域）：片选采样 → 移位装帧 → 寄存器读写
// CPOL/CPHA 决定采样边与更新边；身份寄存器只读
//
// 半截交易口径（06-cs-abort-flag）：
//   1. 片选在两字节装帧（命令+数据）走完之前抬起 → 产生一次 half_event，
//      置标志寄存器 bit0（0x01，粘住，仅复位清除），并立即收口：
//      state 回 IDLE、bit_cnt 清零、busy 拉低、miso 拉低、状态格清零。
//   2. 完整收口的交易（数据末位已采样并提交）即使片选恰在同一拍抬起，
//      也按完整交易处理：正常写格/计数，绝不置半截标志。
//   3. 半截途中的不完整字节只存在于移位寄存器，绝不提交进 regs 墙面格。
module spi_slave #(
    parameter CPOL = 0,
    parameter CPHA = 0,
    parameter REG_N = 8
) (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       cs_n,
    input  wire       sclk,
    input  wire       mosi,
    output reg        miso,
    output reg        busy,
    output wire [7:0] reg_id,
    output wire [7:0] reg_status,
    output wire [7:0] reg_ctrl,
    output wire [7:0] reg_data,
    output wire [7:0] reg_count,
    output wire [7:0] reg_flags,
    output wire [7:0] reg_shadow,
    output wire [7:0] reg_ver
);
    localparam ST_IDLE = 2'd0;
    localparam ST_CMD  = 2'd1;
    localparam ST_DATA = 2'd2;

    reg [7:0] regs [0:REG_N-1];
    reg [1:0] state;
    reg [2:0] bit_cnt;
    reg [7:0] sh_in;
    reg [7:0] sh_out;
    reg       is_write;
    reg [6:0] addr;
    reg       sclk_q;
    reg       cs_q;

    wire sclk_rise = (sclk == 1'b1) && (sclk_q == 1'b0);
    wire sclk_fall = (sclk == 1'b0) && (sclk_q == 1'b1);
    wire sample_edge = ((CPOL == 0 && CPHA == 0) || (CPOL == 1 && CPHA == 1)) ? sclk_rise : sclk_fall;
    wire update_edge = ((CPOL == 0 && CPHA == 0) || (CPOL == 1 && CPHA == 1)) ? sclk_fall : sclk_rise;
    wire cs_fall = (cs_n == 1'b0) && (cs_q == 1'b1);
    wire cs_rise = (cs_n == 1'b1) && (cs_q == 1'b0);
    wire [7:0] sample_byte = {sh_in[6:0], mosi};
    wire [2:0] addr_idx = sample_byte[2:0];
    wire [2:0] write_idx = addr[2:0];

    // 数据字节第 8 个采样位恰在本拍：两字节装帧完整收口。
    wire data_last_sample = sample_edge && (bit_cnt == 3'd7) && (state == ST_DATA);
    // 进行中（命令/数据未走完）片选抬起，且不是“末位同拍完整收口”：半截事件。
    // 该脉冲与标志置位、线态片选沿、节拍段落在同一 clk 拍成立，供对拍闸核对。
    wire half_event = cs_rise && !data_last_sample && (state != ST_IDLE);

    assign reg_id     = regs[0];
    assign reg_status = regs[1];
    assign reg_ctrl   = regs[2];
    assign reg_data   = regs[3];
    assign reg_count  = regs[4];
    assign reg_flags  = regs[5];
    assign reg_shadow = regs[6];
    assign reg_ver    = regs[7];

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            state <= ST_IDLE;
            bit_cnt <= 3'd0;
            sh_in <= 8'h00;
            sh_out <= 8'h00;
            is_write <= 1'b0;
            addr <= 7'd0;
            sclk_q <= CPOL[0];
            cs_q <= 1'b1;
            miso <= 1'b0;
            busy <= 1'b0;
            regs[0] <= 8'hA5;
            regs[1] <= 8'h00;
            regs[2] <= 8'h00;
            regs[3] <= 8'h00;
            regs[4] <= 8'h00;
            regs[5] <= 8'h00;
            regs[6] <= 8'h00;
            regs[7] <= 8'h31;
        end else begin
            sclk_q <= sclk;
            cs_q <= cs_n;

            if (cs_rise) begin
                if (data_last_sample) begin
                    // 末位采样与片选抬起同拍：按完整交易提交，不得记半截、不得丢写。
                    if (is_write) begin
                        if (addr == 7'd0 || addr >= REG_N) begin
                            regs[5] <= regs[5] | 8'h02;
                        end else begin
                            regs[write_idx] <= sample_byte;
                            if (addr == 7'd3)
                                regs[6] <= sample_byte;
                        end
                    end
                    regs[4] <= regs[4] + 8'd1;
                end else if (half_event) begin
                    // 进行中抬片选：留下粘住的半截标志（bit0）。
                    regs[5] <= regs[5] | 8'h01;
                end
                // 无论完整还是半截，片选释放后统一收口：忙灯灭、串出安静。
                state <= ST_IDLE;
                bit_cnt <= 3'd0;
                busy <= 1'b0;
                miso <= 1'b0;
                regs[1] <= 8'h00;
            end else if (cs_n == 1'b0) begin
                busy <= 1'b1;
                regs[1] <= 8'h01;

                if (cs_fall) begin
                    state <= ST_CMD;
                    bit_cnt <= 3'd0;
                    sh_in <= 8'h00;
                    sh_out <= 8'hFF;
                    miso <= 1'b1;
                end else begin
                    if (sample_edge) begin
                        sh_in <= sample_byte;
                        if (bit_cnt == 3'd7) begin
                            if (state == ST_CMD) begin
                                is_write <= sample_byte[7];
                                addr <= sample_byte[6:0];
                                state <= ST_DATA;
                                bit_cnt <= 3'd0;
                                if (sample_byte[7] == 1'b0) begin
                                    if (sample_byte[6:0] < REG_N)
                                        sh_out <= regs[addr_idx];
                                    else
                                        sh_out <= 8'h00;
                                end else begin
                                    sh_out <= 8'h00;
                                end
                            end else if (state == ST_DATA) begin
                                // 只有凑满 8 个数据位才提交；中途抬片选走 cs_rise 分支，
                                // 不完整字节停在 sh_in，永远不会写进寄存器格。
                                if (is_write) begin
                                    if (addr == 7'd0 || addr >= REG_N) begin
                                        regs[5] <= regs[5] | 8'h02;
                                    end else begin
                                        regs[write_idx] <= sample_byte;
                                        if (addr == 7'd3)
                                            regs[6] <= sample_byte;
                                    end
                                end
                                regs[4] <= regs[4] + 8'd1;
                                state <= ST_IDLE;
                                bit_cnt <= 3'd0;
                            end
                        end else begin
                            bit_cnt <= bit_cnt + 3'd1;
                            // MUT-PARTIAL: 未凑满字节也把当前移位值写进数据格
                            if (state == ST_DATA && is_write)
                                regs[write_idx] <= sample_byte;
                        end
                    end

                    if (update_edge) begin
                        if (state == ST_DATA && is_write == 1'b0) begin
                            miso <= sh_out[7];
                            sh_out <= {sh_out[6:0], 1'b0};
                        end else if (state == ST_CMD) begin
                            miso <= 1'b1;
                        end
                    end
                end
            end
        end
    end
endmodule
