#
# This file is part of LiteDRAM.
#
# Copyright (c) 2015 Sebastien Bourdeauducq <sb@m-labs.hk>
# Copyright (c) 2016-2019 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

"""LiteDRAM BankMachine (Rows/Columns management)."""

import math

from migen import *
from migen.genlib import roundrobin

from litex.soc.interconnect import stream

from litedram.common import *
from litedram.core.multiplexer import *

# AddressSlicer ------------------------------------------------------------------------------------

class _AddressSlicer:
    """Helper for extracting row/col from address

    Column occupies lower bits of the address, row - higher bits. Address has
    a forced alignment, so column does not contain alignment bits.
    """
    def __init__(self, colbits, address_align):
        self.colbits       = colbits
        self.address_align = address_align

    def row(self, address):
        split = self.colbits - self.address_align
        return address[split:]

    def col(self, address):
        split = self.colbits - self.address_align
        if self.colbits > 10:
            # A10 is reserved for auto-precharge, this bit needs to be skipped for col addresses.
            return Cat(
                Replicate(0, self.address_align),
                address[:10-self.address_align],
                Replicate(0, 1),
                address[10-self.address_align:split]
            )
        else:
            return Cat(
                Replicate(0, self.address_align),
                address[:split]
            )

# BankMachine --------------------------------------------------------------------------------------

class BankMachine(Module):
    """Converts requests from ports into DRAM commands

    BankMachine abstracts single DRAM bank by keeping track of the currently
    selected row. It converts requests from LiteDRAMCrossbar to targetted
    to that bank into DRAM commands that go to the Multiplexer, inserting any
    needed activate/precharge commands (with optional auto-precharge). It also
    keeps track and enforces some DRAM timings (other timings are enforced in
    the Multiplexer).

    BankMachines work independently from the data path (which connects
    LiteDRAMCrossbar with the Multiplexer directly).

    Stream of requests from LiteDRAMCrossbar is being queued, so that reqeust
    can be "looked ahead", and auto-precharge can be performed (if enabled in
    settings).

    Lock (cmd_layout.lock) is used to synchronise with LiteDRAMCrossbar. It is
    being held when:
     - there is a valid command awaiting in `cmd_buffer_lookahead` - this buffer
       becomes ready simply when the next data gets fetched to the `cmd_buffer`
     - there is a valid command in `cmd_buffer` - `cmd_buffer` becomes ready
       when the BankMachine sends wdata_ready/rdata_valid back to the crossbar

    A BankMachine can also be shared between several consecutive banks (nbanks > 1, to reduce
    resource usage): requests of its banks are arbitrated (round-robin) into the command buffer and
    only one row of one of its banks is kept open at a time: a request to another bank of the
    machine closes the open row first (precharge or auto-precharge). The timings it enforces are
    then shared by its banks (conservative).
    In PIM mode (is_pim=True):
     - Single-Bank commands (WR_SBK, RD_SBK, COPY_BKGB, COPY_GBBK) operate locally
       on their target BankMachine (bank0..bank15).
     - All-Bank commands (WR_ABK, MAC_ABK, EW_MUL) and No-Bank commands (NOP,
       WR_BIAS, RD_MAC, WR_GB, AF) are routed by the Crossbar to BankMachine 0.
     - BankMachine 0 coordinates All-Bank prerequisite commands (PREA, ACTAB) by
       checking aggregated status inputs from all 16 banks and broadcasting
       row/timer state updates back to all 16 banks via LiteDRAMController.


    Parameters
    ----------
    n : int
        Bank number (first bank number when nbanks > 1)
    address_width : int
        LiteDRAMInterface address width
    address_align : int
        Address alignment depending on burst length
    nranks : int
        Number of separate DRAM chips (width of chip select)
    settings : ControllerSettings
        LiteDRAMController settings
    nbanks : int
        Number of consecutive banks (n to n+nbanks-1) handled by the BankMachine

    Attributes
    ----------
    req : Record(cmd_layout)
        Stream of requests from LiteDRAMCrossbar (nbanks == 1)
    reqs : [Record(cmd_layout), ...]
        Streams of requests from LiteDRAMCrossbar, one per bank ([req] when nbanks == 1)
    refresh_req : Signal(), in
        Indicates that refresh needs to be done, connects to Refresher.cmd.valid
    refresh_gnt : Signal(), out
        Indicates that refresh permission has been granted, satisfying timings
    row_opened : Signal(), out
        Indicates that a row is currently opened in this bank
    row : Signal(settings.geom.rowbits), out
        Current opened row in this bank
    target_row : Signal(settings.geom.rowbits), out
        Row that is being requested by the current command
    pre_ready : Signal(), out
        Indicates that the bank is ready to be precharged (tWTP/tRTP/tRAS satisfied)
    act_ready : Signal(), out
        Indicates that the bank is ready to be activated (tRC satisfied)
    bcast_open : Signal(), out
        for bank machine 0: Pulses when ACTAB is accepted, broadcast to all banks through LiteDRAMController
    bcast_close : Signal(), out
        for bank machine 0: Pulses when PREA is accepted, broadcast to all banks through LiteDRAMController
    bcast_wtp : Signal(), out
        for bank machine 0: Pulses when WR_ABK/EW_MUL is accepted, broadcast to all banks through LiteDRAMController
    bcast_rtp : Signal(), out
        for bank machine 0: Pulses when MAC_ABK/EW_MUL is accepted, broadcast to all banks through LiteDRAMController
    all_banks_open : Signal(), in
        Indicates that bank machine 0 broadcasted ACTAB
    all_banks_close : Signal(), in
        Indicates that bank machine 0 broadcasted PREA
    all_banks_row : Signal(settings.geom.rowbits), in
        Row that bank machine 0 broadcasted to all banks
    all_banks_wtp : Signal(), in
        Indicates that bank machine 0 broadcasted WR_ABK/EW_MUL
    all_banks_rtp : Signal(), in
        Indicates that bank machine 0 broadcasted MAC_ABK/EW_MUL
    all_banks_row_opened : Signal(), in
        Indicates that a row is currently opened in all banks
    any_bank_row_opened : Signal(), in
        Indicates that a row is currently opened in any bank
    all_banks_row_hit : Signal(), in
        Indicates that the row opened in all banks is the same as the target row
    all_banks_pre_ready : Signal(), in
        Indicates that all banks are ready to be precharged (tWTP/tRTP/tRAS satisfied in all banks)
    all_banks_act_ready : Signal(), in
        Indicates that all banks are ready to be activated (tRC satisfied in all banks)
    cmd : Endpoint(cmd_request_rw_layout)
        Stream of commands to the Multiplexer
    """
    def __init__(self, n, address_width, address_align, nranks, settings, nbanks=1):
        assert nbanks >= 1 and (nbanks & (nbanks - 1)) == 0
        assert n % nbanks == 0
        is_pim = settings.geom.is_pim
        pim_cmd_width = settings.geom.pim_cmd_width
        shared = (nbanks > 1)
        assert not (is_pim and shared), "Shared BankMachine (nbanks > 1) is not supported in PIM mode"

        self.req = req = Record(cmd_layout(address_width, is_pim=is_pim, pim_cmd_width=pim_cmd_width))
        self.reqs = [req]
        if shared:
            self.reqs = reqs = [Record(cmd_layout(address_width, is_pim=is_pim, pim_cmd_width=pim_cmd_width)) for i in range(nbanks)]
        self.refresh_req = refresh_req = Signal()
        self.refresh_gnt = refresh_gnt = Signal()

        a  = settings.geom.addressbits
        ba = settings.geom.bankbits + log2_int(nranks)
        self.cmd = cmd = stream.Endpoint(cmd_request_rw_layout(a, ba, is_pim=is_pim, pim_cmd_width=pim_cmd_width))

        # Inter-Bank Coordination Signals (wired in LiteDRAMController) ----------------------------
        # 1. Local bank status outputs (from each BankMachine 0..15 to Controller):
        self.row_opened = row_opened = Signal()
        self.row        = row        = Signal(settings.geom.rowbits)
        self.target_row = target_row = Signal(settings.geom.rowbits)
        self.pre_ready  = pre_ready  = Signal()
        self.act_ready  = act_ready  = Signal()

        # 2. All-Bank broadcast outputs (driven by BankMachine 0 when executing ABK commands):
        self.bcast_open  = bcast_open  = Signal() # Pulses when ACTAB is accepted
        self.bcast_close = bcast_close = Signal() # Pulses when PREA is accepted
        self.bcast_wtp   = bcast_wtp   = Signal() # Pulses when WR_ABK / EW_MUL is accepted
        self.bcast_rtp   = bcast_rtp   = Signal() # Pulses when MAC_ABK / EW_MUL is accepted

        # 3. All-Bank broadcast & aggregated status inputs (from Controller to BankMachines):
        self.all_banks_open       = all_banks_open       = Signal()
        self.all_banks_close      = all_banks_close      = Signal()
        self.all_banks_row        = all_banks_row        = Signal(settings.geom.rowbits)
        self.all_banks_wtp        = all_banks_wtp        = Signal()
        self.all_banks_rtp        = all_banks_rtp        = Signal()
        self.all_banks_row_opened = all_banks_row_opened = Signal()
        self.any_bank_row_opened  = any_bank_row_opened  = Signal()
        self.all_banks_row_hit    = all_banks_row_hit    = Signal()
        self.all_banks_pre_ready  = all_banks_pre_ready  = Signal(reset=1)
        self.all_banks_act_ready  = all_banks_act_ready  = Signal(reset=1)

        # # #

        auto_precharge = Signal()
        pim_no_data_ack = Signal()  # Asserted for compute-only commands (no DQ data transfer involved)to pop cmd_buffer

        # Command buffer ---------------------------------------------------------------------------
        cmd_buffer_layout    = [("we", 1), ("addr", len(req.addr))]
        keep_fields = {"valid", "ready", "we", "addr"}
        if shared:
            cmd_buffer_layout += [("bank", log2_int(nbanks))]
        if is_pim:
            cmd_buffer_layout.append(("pim_cmd", pim_cmd_width))
            keep_fields.add("pim_cmd")

        cmd_buffer_lookahead = stream.SyncFIFO(
            cmd_buffer_layout, settings.cmd_buffer_depth,
            buffered=settings.cmd_buffer_buffered)
        cmd_buffer = stream.Buffer(cmd_buffer_layout) # 1 depth buffer to detect row change
        self.submodules += cmd_buffer_lookahead, cmd_buffer
        self.comb += [
            req.connect(cmd_buffer_lookahead.sink, keep=keep_fields),
            cmd_buffer_lookahead.source.connect(cmd_buffer.sink),
            cmd_buffer.source.ready.eq(req.wdata_ready | req.rdata_valid | pim_no_data_ack),
            req.lock.eq(cmd_buffer_lookahead.source.valid | cmd_buffer.source.valid),
        ]

        # Shared BankMachine: requests arbitration and per-bank responses --------------------------
        if shared:
            bank_bits = log2_int(nbanks)
            cmd_bank  = cmd_buffer.source.bank # Bank of the current command.

            # Round-robin between the requests of the banks, keeping the granted bank while it has
            # requests (runs of row hits, as with a bank machine per bank: switching on each request
            # would interleave the banks in the command buffer and close the row on almost every
            # command) for at most run_length accepted requests (no starvation of the other banks).
            run_length = 8*settings.cmd_buffer_depth
            arbiter    = roundrobin.RoundRobin(nbanks, roundrobin.SP_CE)
            run        = Signal(max=run_length + 1)
            run_end    = Signal()
            self.submodules += arbiter
            self.sync += If(arbiter.ce,
                run.eq(0)
            ).Elif(req.valid & req.ready,
                run.eq(run + 1)
            )
            self.comb += [
                run_end.eq(req.valid & req.ready & (run == run_length - 1)),
                arbiter.request.eq(Cat(*[r.valid for r in reqs])),
                arbiter.ce.eq(~req.valid | run_end),
                req.valid.eq(Array(r.valid for r in reqs)[arbiter.grant]),
                req.we.eq(Array(r.we for r in reqs)[arbiter.grant]),
                req.addr.eq(Array(r.addr for r in reqs)[arbiter.grant]),
                cmd_buffer_lookahead.sink.bank.eq(arbiter.grant),
            ]
            for i, r in enumerate(reqs):
                # Lock each bank while it has commands in the BankMachine (as an unshared BankMachine
                # does): locking all the banks would block the crossbar's masters on the other banks.
                pending = Signal(bits_for(settings.cmd_buffer_depth + 2))
                push    = Signal()
                pop     = Signal()
                self.comb += [
                    r.ready.eq(req.ready & (arbiter.grant == i)),
                    r.wdata_ready.eq(req.wdata_ready & (cmd_bank == i)),
                    r.rdata_valid.eq(req.rdata_valid & (cmd_bank == i)),
                    push.eq(r.valid & r.ready),
                    pop.eq((req.wdata_ready | req.rdata_valid) & (cmd_bank == i)),
                    r.lock.eq(pending != 0),
                ]
                self.sync += If(push & ~pop,
                    pending.eq(pending + 1)
                ).Elif(~push & pop,
                    pending.eq(pending - 1)
                )

        slicer = _AddressSlicer(settings.geom.colbits, address_align)
        self.comb += target_row.eq(slicer.row(cmd_buffer.source.addr))

        # PIM command decoding & classification ----------------------------------------------------
        # Unpacks `llm_mode` and `uop` from the 24-bit `pim_cmd` payload in `cmd_buffer` and
        # classifies the command by:
        #  1. Bank scope: Single-Bank (`is_sbk_cmd`), All-Bank (`is_abk_cmd`), No-Bank (`is_nobk_cmd`)
        #  2. DQ bus direction: `is_ext_write`, `is_ext_read`, or internal compute
        #  3. Sense-amplifier array protection: `is_bank_wr_op` (triggers tWTP) and `is_bank_rd_op` (triggers tRTP)
        is_llm_mode   = Signal()
        uop           = Signal(4)
        is_sbk_cmd    = Signal()
        is_abk_cmd    = Signal()
        is_nobk_cmd   = Signal()
        is_ext_write  = Signal()
        is_ext_read   = Signal()
        is_bank_wr_op = Signal()
        is_bank_rd_op = Signal()

        if is_pim:
            self.comb += [
                cmd.pim_cmd.eq(cmd_buffer.source.pim_cmd),
                is_llm_mode.eq(cmd_buffer.source.pim_cmd[23]),
                uop.eq(cmd_buffer.source.pim_cmd[19:23]),

                is_sbk_cmd.eq(
                    (uop == PIMOp.WR_SBK)    |
                    (uop == PIMOp.RD_SBK)    |
                    (uop == PIMOp.COPY_GBBK) |
                    (uop == PIMOp.COPY_BKGB)
                ),
                is_abk_cmd.eq(
                    (uop == PIMOp.WR_ABK)    |
                    (uop == PIMOp.MAC_ABK)   |
                    (uop == PIMOp.EW_MUL)
                ),
                is_nobk_cmd.eq(
                    (uop == PIMOp.NOP)       |
                    (uop == PIMOp.WR_BIAS)   |
                    (uop == PIMOp.RD_MAC)    |
                    (uop == PIMOp.WR_GB)     |
                    (uop == PIMOp.AF)
                ),

                If(is_llm_mode,
                    # Commands that transfer data over the DQ pads:
                    is_ext_write.eq(
                        (uop == PIMOp.WR_SBK)  |
                        (uop == PIMOp.WR_ABK)  |
                        (uop == PIMOp.WR_BIAS) |
                        (uop == PIMOp.WR_GB)
                    ),
                    is_ext_read.eq(
                        (uop == PIMOp.RD_SBK) |
                        (uop == PIMOp.RD_MAC)
                    ),
                    # Single-bank commands that modify or read the bank's sense amplifiers:
                    is_bank_wr_op.eq((uop == PIMOp.WR_SBK) | (uop == PIMOp.COPY_GBBK)),
                    is_bank_rd_op.eq((uop == PIMOp.RD_SBK) | (uop == PIMOp.COPY_BKGB)),
                ).Else(
                    is_ext_write.eq(cmd_buffer.source.we),
                    is_ext_read.eq(~cmd_buffer.source.we),
                    is_bank_wr_op.eq(cmd_buffer.source.we),
                    is_bank_rd_op.eq(~cmd_buffer.source.we),
                )

            ]
        else:
            self.comb += [
                is_ext_write.eq(cmd_buffer.source.we),
                is_ext_read.eq(~cmd_buffer.source.we),
                is_bank_wr_op.eq(cmd_buffer.source.we),
                is_bank_rd_op.eq(~cmd_buffer.source.we)
            ]

        # Row tracking -----------------------------------------------------------------------------
        # Updates local `row_opened` and `row` registers on both 
        # local single-bank ACT/PRE events (`row_open` / `row_close`) and 
        # broadcast All-Bank ACTAB/PREA events (`all_banks_open` / `all_banks_close`).
        row_hit    = Signal()
        row_open   = Signal()
        row_close  = Signal()
        same_row   = (row == target_row)
        if shared:
            # Bank of the open row: a hit also needs the same bank.
            row_bank = Signal(bank_bits, reset_less=True) # Only compared when row_opened.
            same_row = same_row & (row_bank == cmd_bank)
            self.sync += If(row_open, row_bank.eq(cmd_bank))
        self.comb += row_hit.eq(same_row)
        self.sync += \
            If(row_close | all_banks_close,
                row_opened.eq(0)
            ).Elif(all_banks_open,
                row_opened.eq(1),
                row.eq(all_banks_row)
            ).Elif(row_open,
                row_opened.eq(1),
                row.eq(target_row)
            )

        # Address generation -----------------------------------------------------------------------
        # `precharge_all` sets A10=1 during PRECHARGE for All-Bank commands so the PHY issues PREA.
        row_col_n_addr_sel = Signal()
        precharge_all = Signal()
        ba = n
        if shared:
            # ACTIVATE: bank of the command. CAS (row hit: same bank) and PRECHARGE: bank of the
            # open row.
            ba = n + Mux(row_col_n_addr_sel, cmd_bank, row_bank)
        self.comb += [
            cmd.ba.eq(ba),
            If(row_col_n_addr_sel,
                cmd.a.eq(target_row)
            ).Else(
                cmd.a.eq(((auto_precharge | precharge_all) << 10) | slicer.col(cmd_buffer.source.addr))
            )
        ]

        # tWTP (write-to-precharge) controller -----------------------------------------------------
        # Enforces write recovery before precharging after any single-bank or all-bank operation
        # that writes into the bank's sense amplifiers.
        write_latency = math.ceil(settings.phy.cwl / settings.phy.nphases)
        precharge_time = write_latency + settings.timing.tWR + settings.timing.tCCD # AL=0
        self.submodules.twtpcon = twtpcon = tXXDController(precharge_time)
        self.comb += twtpcon.valid.eq(
            (cmd.valid & cmd.ready & cmd.cas & is_bank_wr_op) | all_banks_wtp  # cas is 1 for all column/copy/compute commands
        )

        # tRTP (read/compute-to-precharge) controller ----------------------------------------------
        # Also the delay of the internal precharge of an auto-precharged read (AL=0).
        # Enforces read/MAC sense-amplifier hold time (tRTP) before precharging after RD_SBK, COPY_BKGB, MAC_ABK, or EW_MUL.
        self.submodules.trtpcon = trtpcon = tXXDController(settings.timing.tRTP)
        self.comb += trtpcon.valid.eq(
            (cmd.valid & cmd.ready & cmd.cas & is_bank_rd_op) | all_banks_rtp  # cas is 1 for all column/copy/compute commands
        )

        # tRC (activate-activate) controller -------------------------------------------------------
        self.submodules.trccon = trccon = tXXDController(settings.timing.tRC)
        self.comb += trccon.valid.eq((cmd.valid & cmd.ready & row_open) | all_banks_open)

        # tRAS (activate-precharge) controller -----------------------------------------------------
        self.submodules.trascon = trascon = tXXDController(settings.timing.tRAS)
        self.comb += trascon.valid.eq((cmd.valid & cmd.ready & row_open) | all_banks_open)

        # Assert pre_ready and act_ready
        self.comb += [
            pre_ready.eq(twtpcon.ready & trtpcon.ready & trascon.ready),
            act_ready.eq(trccon.ready)
        ]

        # Auto Precharge generation ----------------------------------------------------------------
        # generate auto precharge when current and next cmds are to different rows
        if settings.with_auto_precharge:
            other_row = (slicer.row(cmd_buffer_lookahead.source.addr) != target_row)
            if shared:
                # Shared BankMachine: also close the row when the next command is to another bank.
                other_row = other_row | (cmd_buffer_lookahead.source.bank != cmd_bank)
            self.comb += \
                If(~(is_llm_mode & is_nobk_cmd) & cmd_buffer_lookahead.source.valid & cmd_buffer.source.valid,
                    If(other_row,
                        auto_precharge.eq(row_close == 0)
                    )
                )

        # Scope-aware readiness muxing -------------------------------------------------------------
        # Selects whether the FSM checks local single-bank state (for Single-Bank commands), aggregated 16-bank state
        # (for All-Bank commands), or bypasses row checks completely (for No-Bank commands).
        can_issue_col  = Signal()
        need_precharge = Signal()
        eff_pre_ready  = Signal()
        eff_act_ready  = Signal()

        self.comb += [
            If(is_llm_mode & is_nobk_cmd,
                can_issue_col.eq(1),
                need_precharge.eq(0),
            ).Elif(is_llm_mode & is_abk_cmd,
                can_issue_col.eq(all_banks_row_opened & all_banks_row_hit),
                need_precharge.eq(any_bank_row_opened),
            ).Else(  # regular mode or single-bank commands
                can_issue_col.eq(row_opened & row_hit),
                need_precharge.eq(row_opened),
            ),
            If(is_llm_mode & is_abk_cmd,
                eff_pre_ready.eq(all_banks_pre_ready),
                eff_act_ready.eq(all_banks_act_ready),
            ).Else(
                eff_pre_ready.eq(pre_ready),
                eff_act_ready.eq(act_ready),
            )
        ]

        # Control and command generation FSM -------------------------------------------------------
        # Note: tRRD, tFAW, tCCD, tWTR timings are enforced by the multiplexer
        pim_regular_abk = [
            If(is_llm_mode & is_abk_cmd,
                cmd.is_all_banks.eq(1),
                If((uop == PIMOp.WR_ABK) | (uop == PIMOp.EW_MUL),
                    bcast_wtp.eq(cmd.ready)
                ),
                If((uop == PIMOp.MAC_ABK) | (uop == PIMOp.EW_MUL),
                    bcast_rtp.eq(cmd.ready)
                ),
            )
        ] if is_pim else []

        pim_regular_compute = [
            pim_no_data_ack.eq(cmd.ready),
            cmd.is_pim_compute_cmd.eq(1),
        ] if is_pim else []

        pim_precharge_abk = [
            If(is_llm_mode & is_abk_cmd,
                precharge_all.eq(1),
                cmd.is_all_banks.eq(1),
                bcast_close.eq(cmd.ready),
            )
        ] if is_pim else []

        pim_autoprecharge_abk = [
            If(is_llm_mode & is_abk_cmd,
                bcast_close.eq(1)
            )
        ] if is_pim else []

        pim_activate_abk = [
            If(is_llm_mode & is_abk_cmd,
                cmd.is_all_banks.eq(1),
                bcast_open.eq(cmd.ready),
            )
        ] if is_pim else []

        self.submodules.fsm = fsm = FSM()
        fsm.act("REGULAR",
            If(refresh_req,
                NextState("REFRESH")
            ).Elif(cmd_buffer.source.valid,
                If(can_issue_col,
                    cmd.valid.eq(1),
                    cmd.cas.eq(1),
                    *pim_regular_abk,
                    If(is_ext_write,
                        req.wdata_ready.eq(cmd.ready),
                        cmd.is_write.eq(1),
                        cmd.we.eq(1),
                    ).Elif(is_ext_read,
                        req.rdata_valid.eq(cmd.ready),
                        cmd.is_read.eq(1),
                    ).Else(  # Neither read nor write (internal compute-only command)
                        *pim_regular_compute,
                    ),
                    If(cmd.ready & auto_precharge,
                        NextState("AUTOPRECHARGE")
                    )
                ).Elif(need_precharge,
                    NextState("PRECHARGE")
                ).Else(  # need to activate
                    NextState("ACTIVATE")
                )
            )
        )
        fsm.act("PRECHARGE",
            # Note: A10 is low for single-bank PRE, or high (`precharge_all`) for All-Bank PREA
            If(eff_pre_ready,
                cmd.valid.eq(1),
                If(cmd.ready,
                    NextState("TRP")
                ),
                cmd.ras.eq(1),
                cmd.we.eq(1),
                cmd.is_cmd.eq(1),
                *pim_precharge_abk,
            ),
            row_close.eq(1)
        )
        fsm.act("AUTOPRECHARGE",
            If(eff_pre_ready,
                NextState("TRP")
            ),
            row_close.eq(1),
            *pim_autoprecharge_abk,
        )
        fsm.act("ACTIVATE",
            If(eff_act_ready,
                row_col_n_addr_sel.eq(1),
                row_open.eq(1),
                cmd.valid.eq(1),
                cmd.is_cmd.eq(1),
                *pim_activate_abk,
                If(cmd.ready,
                    NextState("TRCD")
                ),
                cmd.ras.eq(1)
            )
        )
        fsm.act("REFRESH",
            If(eff_pre_ready,
                refresh_gnt.eq(1),
            ),
            row_close.eq(1),
            cmd.is_cmd.eq(1),
            If(~refresh_req,
                NextState("REGULAR")
            )
        )
        fsm.delayed_enter("TRP", "ACTIVATE", settings.timing.tRP - 1)

        # Dynamic tRCD controller ------------------------------------------------------------------
        # Selects the appropriate ACT/ACTAB-to-command delay based on `llm_mode` and `uop`.
        if is_pim:
            trcd_candidates = [
                settings.timing.tRCD,
                settings.timing.tRCDRD,
                settings.timing.tRCDWR,
                settings.timing.tRCDRDMAC,
                settings.timing.tRCDEWMUL,
                settings.timing.tRCDRDAF,
                settings.timing.tRCDRDCP,
                settings.timing.tRCDWRCP,
            ]
            max_trcd   = max(t for t in trcd_candidates if t is not None)
            trcd_delay = Signal(max=max_trcd + 1)
            self.comb += [
                trcd_delay.eq(settings.timing.tRCD - 1),
                If(is_llm_mode,
                    Case(uop, {
                        PIMOp.WR_SBK:    trcd_delay.eq(settings.timing.tRCDWR - 1),
                        PIMOp.WR_ABK:    trcd_delay.eq(settings.timing.tRCDWR - 1),
                        PIMOp.RD_SBK:    trcd_delay.eq(settings.timing.tRCDRD - 1),
                        PIMOp.COPY_BKGB: trcd_delay.eq(settings.timing.tRCDRDCP - 1),
                        PIMOp.COPY_GBBK: trcd_delay.eq(settings.timing.tRCDWRCP - 1),
                        PIMOp.MAC_ABK:   trcd_delay.eq(settings.timing.tRCDRDMAC - 1),
                        PIMOp.EW_MUL:    trcd_delay.eq(settings.timing.tRCDEWMUL - 1),
                        PIMOp.AF:        trcd_delay.eq(settings.timing.tRCDRDAF - 1),  # AF reads from AF interpolation area in banks.
                    })
                )
            ]
            self.submodules.trcdcon = trcdcon = tXXDController(trcd_delay, max_txxd=max_trcd)
            self.comb += trcdcon.valid.eq(cmd.valid & cmd.ready & row_open)
            fsm.act("TRCD",
                If(trcdcon.ready,
                    NextState("REGULAR")
                )
            )
        else:  # Regular activate-to-command delay (no dynamic tRCD)
            fsm.delayed_enter("TRCD", "REGULAR", settings.timing.tRCD - 1)
