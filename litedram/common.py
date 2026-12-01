#
# This file is part of LiteDRAM.
#
# Copyright (c) 2016-2019 Florent Kermarrec <florent@enjoy-digital.fr>
# Copyright (c) 2018 John Sully <john@csquare.ca>
# Copyright (c) 2018 bunnie <bunnie@kosagi.com>
# Copyright (c) 2020-2021 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: BSD-2-Clause

import math
from functools import reduce
from operator import add
from collections import OrderedDict
from typing import Union, Optional

from migen import *

from litex.soc.interconnect import stream

# Helpers ------------------------------------------------------------------------------------------

burst_lengths = {
    "SDR":    1,
    "DDR":    4,
    "LPDDR":  4,
    "DDR2":   4,
    "DDR3":   8,
    "RPC":    16,
    "DDR4":   8,
    "LPDDR4": 16,
    "LPDDR5": 16,
}

def get_default_cl_cwl(memtype, tck):
    """Default (CL, CWL) at a DRAM clock period tck (s): the latencies of the slowest bin whose
    maximum rate is at least the DRAM's. The bins are keyed on their exact JEDEC rates (in MT/s
    for the DDRs: DDR3-1066 is 3200/3 MT/s, i.e. tCK = 1.875 ns), with 1 fs of tolerance for the
    tck computed from a sys_clk frequency."""
    f_to_cl_cwl = OrderedDict()
    if memtype == "SDR":
        f_to_cl_cwl[100e6]    = (2, None)
        f_to_cl_cwl[400e6/3]  = (3, None)
        f_to_cl_cwl[500e6/3]  = (3, None) # -6 grades.
        f_to_cl_cwl[200e6]    = (3, None) # -5 grades.
    elif memtype == "DDR2":
        f_to_cl_cwl[400e6]    = (3, 2)
        f_to_cl_cwl[1600e6/3] = (4, 3)
        f_to_cl_cwl[2000e6/3] = (5, 4)
        f_to_cl_cwl[800e6]    = (6, 5)
        f_to_cl_cwl[3200e6/3] = (7, 5)
    elif memtype == "DDR3":
        f_to_cl_cwl[800e6]    = ( 6, 5)
        f_to_cl_cwl[3200e6/3] = ( 7, 6)
        f_to_cl_cwl[4000e6/3] = (10, 7)
        f_to_cl_cwl[1600e6]   = (11, 8)
        f_to_cl_cwl[5600e6/3] = (13, 9)
    elif memtype == "DDR4":
        f_to_cl_cwl[4000e6/3] = (9,   9)
        f_to_cl_cwl[1600e6]   = (11,  9)
        f_to_cl_cwl[5600e6/3] = (13, 10)
        f_to_cl_cwl[6400e6/3] = (15, 11)
        f_to_cl_cwl[2400e6]   = (16, 12)
        f_to_cl_cwl[8000e6/3] = (18, 14)
    else:
        raise ValueError
    for f, (cl, cwl) in f_to_cl_cwl.items():
        m = 2 if "DDR" in memtype else 1
        if tck >= m/f - 1e-15:
            return cl, cwl
    raise ValueError

def get_default_cl(memtype, tck):
    cl, _ = get_default_cl_cwl(memtype, tck)
    return cl

def get_default_cwl(memtype, tck):
    _, cwl = get_default_cl_cwl(memtype, tck)
    return cwl

def get_sys_latency(nphases, cas_latency):
    return math.ceil(cas_latency/nphases)

def get_sys_phase(nphases, sys_latency, cas_latency):
    return sys_latency*nphases - cas_latency

# PHY Pads Transformers ----------------------------------------------------------------------------

class PHYPadsReducer:
    """PHY Pads Reducer

    Reduce DRAM pads to only use specific modules.

    For testing purposes, we often need to use only some of the DRAM modules. PHYPadsReducer allows
    selecting specific modules and avoid re-definining dram pins in the Platform for this.
    """
    def __init__(self, pads, modules, with_cat=False):
        self.pads     = pads
        self.modules  = modules
        self.with_cat = with_cat

    def __getattr__(self, name):
        if name in ["dq"]:
            r = Array([getattr(self.pads, name)[8*i + j]
                for i in self.modules
                for j in range(8)])
            return r if not self.with_cat else Cat(r)
        if name in ["dm", "dqs", "dqs_p", "dqs_n"]:
            r = Array([getattr(self.pads, name)[i] for i in self.modules])
            return r if not self.with_cat else Cat(r)
        else:
            return getattr(self.pads, name)

class PHYPadsCombiner:
    """PHY Pads Combiner

    Combine DRAM pads from fully dissociated chips in a unique DRAM pads structure.

    Most generally, DRAM chips are sharing command/address lines between chips (using a fly-by
    topology since DDR3). On some boards, the DRAM chips are using separate command/address lines
    and this combiner can be used to re-create a single pads structure (that will be compatible with
    LiteDRAM's PHYs) to create a single DRAM controller from multiple fully dissociated DRAMs chips.
    """
    def __init__(self, pads):
        if not isinstance(pads, list):
            self.groups = [pads]
        else:
            self.groups = pads
        self.sel = 0

    def sel_group(self, n):
        self.sel = n

    def __getattr__(self, name):
        if name in ["dm", "dq", "dqs", "dqs_p", "dqs_n"]:
            return Array([getattr(self.groups[j], name)[i]
                for i in range(len(getattr(self.groups[0], name)))
                for j in range(len(self.groups))])
        else:
            return getattr(self.groups[self.sel], name)

# BitSlip ------------------------------------------------------------------------------------------

class BitSlip(Module):
    def __init__(self, dw, i=None, o=None, rst=None, slp=None, cycles=1):
        self.i   = Signal(dw) if i is None else i
        self.o   = Signal(dw) if o is None else o
        self.rst = Signal()   if rst is None else rst
        self.slp = Signal()   if slp is None else slp
        assert cycles >= 1

        # # #

        value = Signal(max=cycles*dw, reset=cycles*dw-1)
        self.sync += If(self.slp, value.eq(value + 1))
        self.sync += If(self.rst, value.eq(value.reset))

        r = Signal((cycles+1)*dw, reset_less=True)
        self.sync += r.eq(Cat(r[dw:], self.i))
        cases = {}
        for i in range(cycles*dw):
            cases[i] = self.o.eq(r[i+1:dw+i+1])
        self.comb += Case(value, cases)

# TappedDelayLine ----------------------------------------------------------------------------------

class TappedDelayLine(Module):
    def __init__(self, signal=None, ntaps=1):
        self.input = Signal() if signal is None else signal
        self.taps  = Array(Signal.like(self.input) for i in range(ntaps))
        for i in range(ntaps):
            self.sync += self.taps[i].eq(self.input if i == 0 else self.taps[i-1])
        self.output = self.taps[-1]

# DQS Pattern --------------------------------------------------------------------------------------

class DQSPattern(Module):
    def __init__(self, preamble=None, postamble=None, wlevel_en=0, wlevel_strobe=0, register=False):
        self.preamble  = Signal() if preamble  is None else preamble
        self.postamble = Signal() if postamble is None else postamble
        self.o = Signal(8)

        # # #

        # DQS Pattern transmitted as LSB-first.

        self.comb += [
            self.o.eq(0b01010101),
            If(self.preamble,
                self.o.eq(0b00010101)
            ),
            If(self.postamble,
                self.o.eq(0b01010100)
            ),
            If(wlevel_en,
                self.o.eq(0b00000000),
                If(wlevel_strobe,
                    self.o.eq(0b00000001)
                )
            )
        ]
        if register:
            o = Signal.like(self.o)
            self.sync += o.eq(self.o)
            self.o = o

# Settings -----------------------------------------------------------------------------------------

class Settings:
    def set_attributes(self, attributes):
        for k, v in attributes.items():
            setattr(self, k, v)


class PhySettings(Settings):
    def __init__(self,
            phytype: str,
            memtype: str,  # SDR, DDR, DDR2, ...
            databits: int,  # number of DQ lines
            dfi_databits: int,  # per-phase DFI data width
            nphases: int,  # number of DFI phases
            rdphase: Union[int, Signal],  # phase on which READ command will be issued by MC
            wrphase: Union[int, Signal],  # phase on which WRITE command will be issued by MC
            cl: int,  # latency (DRAM clk) from READ command to first data
            read_latency: int,  # latency (MC clk) from DFI.rddata_en to DFI.rddata_valid
            write_latency: int,  # latency (MC clk) from DFI.wrdata_en to DFI.wrdata
            strobes: Optional[int] = None,  # number of DQS lines
            nranks: int = 1,  # number of DRAM ranks
            cwl: Optional[int] = None,  # latency (DRAM clk) from WRITE command to first data
            cmd_latency: Optional[int] = None,  # additional command latency (MC clk)
            cmd_delay: Optional[int] = None,  # used to force cmd delay during initialization in BIOS
            bitslips: int = 0,  # number of write/read bitslip taps
            delays: int = 0,  # number of write/read delay taps
            read_vref_codes: int = 0,  # number of read VREF codes (0: no read VREF scan)
            # PHY training capabilities
            write_leveling: bool = False,
            write_dq_dqs_training: bool = False,
            write_latency_calibration: bool = False,
            read_leveling: bool = False,
            is_clam_shell: bool = False,
            with_dm: bool = True,
            is_pim: bool = False,
            pim_cmd_width: int = 24,
        ):
        if strobes is None:
            strobes = databits // 8
        self.set_attributes(locals())
        self.cwl = cl if cwl is None else cwl
        self.is_rdimm = False

    # Optional DDR3/DDR4 electrical settings:
    # rtt_nom: Non-Writes on-die termination impedance
    # rtt_wr: Writes on-die termination impedance
    # ron: Output driver impedance
    # tdqs: Termination Data Strobe enable.
    def add_electrical_settings(self, rtt_nom=None, rtt_wr=None, ron=None, tdqs=None):
        assert self.memtype in ["DDR3", "DDR4"]
        if rtt_nom is not None:
            self.rtt_nom = rtt_nom
        if rtt_wr is not None:
            self.rtt_wr = rtt_wr
        if ron is not None:
            self.ron = ron
        if tdqs is not None:
            self.tdqs = tdqs

    # Optional RDIMM configuration
    def set_rdimm(self, tck, rcd_pll_bypass, rcd_ca_cs_drive, rcd_odt_cke_drive, rcd_clk_drive):
        assert self.memtype == "DDR4"
        self.is_rdimm = True
        self.set_attributes(locals())

class GeomSettings(Settings):
    def __init__(self, bankbits, rowbits, colbits, is_pim=False, pim_cmd_width=24):
        self.set_attributes(locals())
        self.addressbits = max(rowbits, colbits)
        self.is_pim = is_pim
        self.pim_cmd_width = pim_cmd_width


class TimingSettings(Settings):
    # Timings are in sys_clk cycles (rounded up with the command phase margin) and are enforced by
    # the controller. nWR is the write recovery in DRAM clocks (RU(tWR/tCK)) as programmed in the
    # DRAM's mode register; when None, the init sequence falls back to tWR*nphases. nCCD is tCCD in
    # DRAM clocks (RU(tCCD/tCK), tCCD_L on DDR4, programmed in MR6); when None, tCCD*nphases. tRTP is
    # the READ to PRECHARGE delay (None: not enforced).
    def __init__(self, tRP, tRCD, tWR, tWTR, tREFI, tRFC, tFAW, tCCD, tRRD, tRC, tRAS, tZQCS,
                 nWR=None, tRTP=None, nCCD=None,
                 tRCDRD=None, tRCDWR=None, tRCDRDMAC=None, tRCDEWMUL=None, tRCDRDAF=None, tRCDRDCP=None, tRCDWRCP=None,
                 tCCDS=None, tCCDL=None, tCLREG=None, tCLGB=None, tCWLREG=None, tCWLGB=None, tWPRE=None,
                 tMODCH=None, tMACLAT=None, tAFLAT=None, tEWMULLAT=None):
        self.set_attributes(locals())
# PIM ISA Definitions -----------------------------------------------------------------------

class PIMOp:
    INVALID   = 0x0
    NOP       = 0x1
    WR_SBK    = 0x2
    RD_SBK    = 0x3
    WR_ABK    = 0x4
    COPY_BKGB = 0x5
    COPY_GBBK = 0x6
    WR_BIAS   = 0x7
    RD_MAC    = 0x8
    WR_GB     = 0x9
    MAC_ABK   = 0xA
    EW_MUL    = 0xB
    AF        = 0xC

# Layouts/Interface --------------------------------------------------------------------------------

def cmd_layout(address_width, is_pim=False, pim_cmd_width=24):
    layout = [
        ("valid",            1, DIR_M_TO_S),
        ("ready",            1, DIR_S_TO_M),
        ("we",               1, DIR_M_TO_S),
        ("addr", address_width, DIR_M_TO_S),
        ("lock",             1, DIR_S_TO_M), # only used internally

        ("wdata_ready",      1, DIR_S_TO_M),
        ("rdata_valid",      1, DIR_S_TO_M)
    ]
    if is_pim:
        layout += [
            ("pim_cmd", pim_cmd_width, DIR_M_TO_S),
        ]
    return layout

def data_layout(data_width):
    return [
        ("wdata",       data_width, DIR_M_TO_S),
        ("wdata_we", data_width//8, DIR_M_TO_S),
        ("rdata",       data_width, DIR_S_TO_M)
    ]

def cmd_request_layout(a, ba, is_pim=False, pim_cmd_width=24):
    layout = [
        ("a",     a),
        ("ba",   ba),
        ("cas",   1),
        ("ras",   1),
        ("we",    1)
    ]
    if is_pim:
        layout += [
            ("pim_cmd", pim_cmd_width),
            ("is_all_banks", 1)  # For *_ABK commands, ACTAB, PREA, etc.
        ]
    return layout

def cmd_request_rw_layout(a, ba, is_pim=False, pim_cmd_width=24):
    layout = cmd_request_layout(a, ba, is_pim, pim_cmd_width) + [
        ("is_cmd", 1),
        ("is_read", 1),
        ("is_write", 1)
    ]
    if is_pim:
        layout += [
            ("is_pim_compute_cmd", 1)  # For PIM compute commands, e.g., MAC_ABK, EW_MUL, AF, etc, where the command is not a read/write (no DQ data involved) 
        ]
    return layout


class LiteDRAMInterface(Record):
    def __init__(self, address_align, settings):
        rankbits = log2_int(settings.phy.nranks)
        self.address_align = address_align
        self.address_width = settings.geom.rowbits + settings.geom.colbits + rankbits - address_align
        self.data_width    = settings.phy.dfi_databits*settings.phy.nphases
        self.nbanks   = settings.phy.nranks*(2**settings.geom.bankbits)
        self.nranks   = settings.phy.nranks
        self.settings = settings
        self.is_pim = settings.geom.is_pim
        self.pim_cmd_width = settings.geom.pim_cmd_width

        layout = [("bank"+str(i), cmd_layout(self.address_width, is_pim=self.is_pim, pim_cmd_width=self.pim_cmd_width)) for i in range(self.nbanks)]
        layout += data_layout(self.data_width)
        Record.__init__(self, layout)

# Ports --------------------------------------------------------------------------------------------

def cmd_description(address_width, is_pim=False, pim_cmd_width=24):
    desc = [
        ("we",               1), # Write (1) or Read (0).
        ("addr", address_width)  # Address (in Controller's words).
    ]
    if is_pim:
        desc += [("pim_cmd", pim_cmd_width)]
    return desc

def wdata_description(data_width):
    return [
        ("data",    data_width), # Write Data.
        ("we",   data_width//8), # Write Data byte enable.
    ]

def rdata_description(data_width):
    return [("data", data_width)] # Read Data.

class LiteDRAMNativePort(Settings):
    def __init__(self, mode, address_width, data_width, clock_domain="sys", id=0, is_pim=False, pim_cmd_width=24):
        self.set_attributes(locals())

        self.flush = Signal()
        self.lock  = Signal()

        self.cmd   = stream.Endpoint(cmd_description(address_width, is_pim=is_pim, pim_cmd_width=pim_cmd_width))
        self.wdata = stream.Endpoint(wdata_description(data_width))
        self.rdata = stream.Endpoint(rdata_description(data_width))

        # retro-compatibility # FIXME: remove
        self.aw = self.address_width
        self.dw = self.data_width
        self.cd = self.clock_domain

    def get_bank_address(self, bank_bits, cba_shift):
        cba_upper = cba_shift + bank_bits
        return self.cmd.addr[cba_shift:cba_upper]

    def get_row_column_address(self, bank_bits, rca_bits, cba_shift):
        cba_upper = cba_shift + bank_bits
        if cba_shift < rca_bits:
            if cba_shift:
                return Cat(self.cmd.addr[:cba_shift], self.cmd.addr[cba_upper:])
            else:
                return self.cmd.addr[cba_upper:]
        else:
            return self.cmd.addr[:cba_shift]

    def get_pim_cmd(self):
        return self.cmd.pim_cmd
    
    def get_llm_mode(self):
        return self.cmd.pim_cmd[23]

    def get_uop(self):
        return self.cmd.pim_cmd[19:23]

    def get_gb(self):
        return self.cmd.pim_cmd[13:19]

    def get_regid(self):
        return self.cmd.pim_cmd[8:13]

    def get_laneid(self):
        return self.cmd.pim_cmd[4:8]

    def get_opid(self):
        return self.cmd.pim_cmd[3:4]

    def get_afid(self):
        return self.cmd.pim_cmd[0:3]

    def connect(self, port):
        return [
            self.cmd.connect(port.cmd),
            self.wdata.connect(port.wdata),
            port.rdata.connect(self.rdata),
            port.flush.eq(self.flush),
            self.lock.eq(port.lock),
        ]

class LiteDRAMNativeWritePort(LiteDRAMNativePort):
    def __init__(self, *args, **kwargs):
        LiteDRAMNativePort.__init__(self, "write", *args, **kwargs)


class LiteDRAMNativeReadPort(LiteDRAMNativePort):
    def __init__(self, *args, **kwargs):
        LiteDRAMNativePort.__init__(self, "read", *args, **kwargs)


# Timing Controllers -------------------------------------------------------------------------------

class tXXDController(Module):
    def __init__(self, txxd, max_txxd=None):
        self.valid = valid = Signal()
        self.ready = ready = Signal(reset=txxd is None)
        ready.attr.add("no_retiming")

        # # #

        if txxd is not None:
            max_val = max_txxd if max_txxd is not None else txxd
            count = Signal(max=max(max_val, 2))
            self.sync += \
                If(valid,
                    count.eq(txxd - 1),
                    If((txxd - 1) == 0,
                        ready.eq(1)
                    ).Else(
                        ready.eq(0)
                    )
                ).Elif(~ready,
                    count.eq(count - 1),
                    If(count == 1,
                        ready.eq(1)
                    )
                )


class tFAWController(Module):
    """Four Activate Window: at most 4 ACTIVATEs in any window of tfaw cycles.

    valid is asserted on the cycle an ACTIVATE is issued (same-cycle handshake with ready). ready
    is registered: its value for cycle t is computed at t-1 from the ACTIVATEs of cycles t-tfaw+1
    to t-1, so that a 5th ACTIVATE is accepted exactly tfaw cycles after the 1st.
    """
    def __init__(self, tfaw):
        self.valid = valid = Signal()
        self.ready = ready = Signal(reset=1)
        ready.attr.add("no_retiming")

        # # #

        # With at most one ACTIVATE per cycle, a window of 4 cycles or less never holds 5 of them.
        if tfaw is not None and tfaw > 4:
            window = Signal(tfaw - 2) # window[i]: ACTIVATE issued i+1 cycles ago.
            count  = Signal(max=tfaw)
            self.sync += window.eq(Cat(valid, window))
            self.comb += count.eq(reduce(add, [window[i] for i in range(tfaw - 2)]) + valid)
            self.sync += ready.eq(count < 4)
