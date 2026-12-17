#
# This file is part of LiteDRAM.
#
# Copyright (c) 2019 David Shah <dave@ds0.me>
# Copyright (c) 2019-2020 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

# 1:2 frequency-ratio DDR3 PHY for Lattice's ECP5
# DDR3: 800 MT/s

from functools import reduce
from operator import or_

import math

from migen import *

from migen.fhdl.specials import Tristate
from migen.genlib.cdc import MultiReg

from litex.gen.genlib.misc import timeline

from litex.soc.interconnect.csr import *

from litedram.common import *
from litedram.phy.dfi import *
from litedram.phy.utils import BitSlip # Not litedram.common.BitSlip (see phy/utils).

# Lattice ECP5 DDR PHY Initialization --------------------------------------------------------------

class ECP5DDRPHYInit(Module):
    def __init__(self):
        self.pause = Signal()
        self.stop  = Signal()
        self.delay = Signal()
        self.reset = Signal()

        # # #

        new_lock = Signal()
        update   = Signal()
        stop     = Signal()
        freeze   = Signal()
        pause    = Signal()
        reset    = Signal()

        # DDRDLLA instance -------------------------------------------------------------------------
        _lock = Signal()
        delay = Signal()
        self.specials += Instance("DDRDLLA",
            i_RST      = ResetSignal("init"),
            i_CLK      = ClockSignal("sys2x"),
            i_UDDCNTLN = ~update,
            i_FREEZE   = freeze,
            o_DDRDEL   = delay,
            o_LOCK     = _lock
        )
        lock   = Signal()
        lock_d = Signal()
        self.specials += MultiReg(_lock, lock, "init")
        self.sync.init += lock_d.eq(lock)
        self.comb += new_lock.eq(lock & ~lock_d)

        # DDRDLLA/DDQBUFM/ECLK initialization sequence ---------------------------------------------
        t = 8 # in cycles
        self.sync.init += [
            # Wait DDRDLLA Lock
            timeline(new_lock, [
                ( 1*t, [freeze.eq(1)]), # Freeze DDRDLLA
                ( 2*t, [  stop.eq(1)]), # Stop ECLK domain
                ( 3*t, [ reset.eq(1)]), # Reset ECLK domain
                ( 4*t, [ reset.eq(0)]), # Release ECLK domain reset
                ( 5*t, [  stop.eq(0)]), # Release ECLK domain stop
                ( 6*t, [freeze.eq(0)]), # Release DDRDLLA freeze
                ( 7*t, [ pause.eq(1)]), # Pause DQSBUFM
                ( 8*t, [update.eq(1)]), # Update DDRDLLA
                ( 9*t, [update.eq(0)]), # Release DDRDMMA update
                (10*t, [ pause.eq(0)]), # Release DQSBUFM pause
            ])
        ]

        # ------------------------------------------------------------------------------------------
        self.comb += [
            self.pause.eq(pause),
            self.stop.eq(stop),
            self.delay.eq(delay),
            self.reset.eq(reset),
        ]

# Lattice ECP5 DDR PHY -----------------------------------------------------------------------------

class ECP5DDRPHY(Module, AutoCSR):
    def __init__(self, pads,
        sys_clk_freq = 100e6,
        cl           = None,
        cwl          = None,
        cmd_delay    = 0,
        clk_polarity = 0,
        dm_remapping = None,
        with_dm      = True,
        csr_cdc      = None,
        io_rst_init  = False,
        cmd_gearing  = "x2"):
        assert isinstance(cmd_delay, int) and cmd_delay < 128
        assert cmd_gearing in ["x2", "x1"]
        pads        = PHYPadsCombiner(pads)
        memtype     = "DDR3"
        tck         = 2/(2*2*sys_clk_freq)
        addressbits = len(pads.a)
        bankbits    = len(pads.ba)
        nranks      = 1 if not hasattr(pads, "cs_n") else len(pads.cs_n)
        databits    = len(pads.dq)
        nphases     = 2
        if not dm_remapping:
            dm_remapping = {}
        assert databits%8 == 0

        # Init -------------------------------------------------------------------------------------
        self.submodules.init = ECP5DDRPHYInit()

        # IO gearing (IOLOGIC/DQSBUFM) reset: sys reset by default. With `io_rst_init`, the init
        # sequence reset pulse, released while the edge clock is stopped, so all the IOLOGIC
        # gearboxes restart on the same ECLK edge. A reset released with ECLK running can reach the
        # IOLOGICs with more than one ECLK period of skew (placement dependent, not timed by
        # nextpnr): pins then come out of reset on different ECLK edges (commands/data misaligned).
        io_rst = self.init.reset if io_rst_init else ResetSignal("sys")

        # CK/command gearing: "x2" (default) uses ODDRX2F (ECLK), only available on the left/right
        # banks. "x1" uses ODDRX1F, without ECLK, so CK/address/command can also be placed on the
        # top banks (as in Lattice's DDR3 pinout guidelines):
        # - Commands from `sys` (each DFI phase on one SCLK edge). ODDRX1F outputs one DRAM clock
        #   cycle earlier than ODDRX2F: the commands are delayed by one phase (phase 1 of the
        #   previous cycle on D0) to keep the same DRAM timings.
        # - CK from `sys2x_ck`, which the CRG has to provide: a PLL output at the DRAM clock
        #   frequency (2x sys), phase shifted from the ECLKSYNCB input. `sys` and DQS go through the
        #   ECLKSYNCB (and CLKDIVF for `sys`) but a CK from the PLL doesn't, so it would come out
        #   early: 45 degrees later works from DDR3-300 to DDR3-600 on ECPIX-5 (1:2 and 1:4), while
        #   0 and 135 or more fail at DDR3-600.
        # DQS/DQ/DM stay on ODDRX2F/IDDRX2F (left/right banks).

        # Parameters -------------------------------------------------------------------------------
        cl  = get_default_cl( memtype, tck) if cl  is None else cl
        cwl = get_default_cwl(memtype, tck) if cwl is None else cwl
        cl_sys_latency  = get_sys_latency(nphases, cl)
        cwl_sys_latency = get_sys_latency(nphases, cwl)

        # Registers --------------------------------------------------------------------------------
        self._dly_sel = CSRStorage(databits//8)

        self._rdly_dq_rst         = CSR()
        self._rdly_dq_inc         = CSR()
        self._rdly_dq_bitslip_rst = CSR()
        self._rdly_dq_bitslip     = CSR()

        self._burstdet_clr  = CSR()
        self._burstdet_seen = CSRStatus(databits//8)

        # CSR write strobes in the PHY clock domain (identity when the PHY runs in the CSR domain,
        # see ecp5ddrphy_with_ratio).
        csr_cdc = csr_cdc or (lambda i: i)
        rdly_dq_rst         = csr_cdc(self._rdly_dq_rst.wr_stb)
        rdly_dq_inc         = csr_cdc(self._rdly_dq_inc.wr_stb)
        rdly_dq_bitslip_rst = csr_cdc(self._rdly_dq_bitslip_rst.wr_stb)
        rdly_dq_bitslip     = csr_cdc(self._rdly_dq_bitslip.wr_stb)
        burstdet_clr        = csr_cdc(self._burstdet_clr.wr_stb)

        # Observation
        self.datavalid = Signal(databits//8)

        # PHY settings -----------------------------------------------------------------------------
        rdphase = get_sys_phase(nphases, cl_sys_latency, cl)
        wrphase = get_sys_phase(nphases, cwl_sys_latency, cwl)
        self.settings = PhySettings(
            phytype       = "ECP5DDRPHY",
            memtype       = memtype,
            databits      = databits,
            dfi_databits  = 4*databits,
            nranks        = nranks,
            nphases       = nphases,
            rdphase       = rdphase,
            wrphase       = wrphase,
            cl            = cl,
            cwl           = cwl,
            read_latency  = cl_sys_latency + 10,
            write_latency = cwl_sys_latency,
            read_leveling = True,
            bitslips      = 4,
            delays        = 8,
            with_dm       = with_dm,
        )

        # DFI Interface ----------------------------------------------------------------------------
        self.dfi = dfi = Interface(addressbits, bankbits, nranks, 4*databits, nphases)

        # # #

        bl8_chunk   = Signal()

        # Iterate on pads groups -------------------------------------------------------------------
        for pads_group in range(len(pads.groups)):
            pads.sel_group(pads_group)

            # Clock --------------------------------------------------------------------------------
            clk_pattern = {0: 0b1010, 1: 0b0101}[clk_polarity]
            for i in range(len(pads.clk_p)):
                if cmd_gearing == "x2":
                    pad_oddrx2f = Signal()
                    self.specials += Instance("ODDRX2F",
                        i_RST  = io_rst,
                        i_SCLK = ClockSignal("sys"),
                        i_ECLK = ClockSignal("sys2x"),
                        **{f"i_D{n}": (clk_pattern >> n) & 0b1 for n in range(4)},
                        o_Q    = pad_oddrx2f
                    )
                else:
                    # Same CK edges as the ODDRX2F pattern for a sys2x_ck in phase with the ECLK.
                    pad_oddrx1f = Signal()
                    self.specials += Instance("ODDRX1F",
                        i_RST  = io_rst,
                        i_SCLK = ClockSignal("sys2x_ck"),
                        **{f"i_D{n}": (clk_pattern >> n) & 0b1 for n in range(2)},
                        o_Q    = pad_oddrx1f
                    )
                self.specials += Instance("DELAYG",
                    p_DEL_VALUE = cmd_delay,
                    i_A         = pad_oddrx2f if cmd_gearing == "x2" else pad_oddrx1f,
                    o_Z         = pads.clk_p[i]
                )

            # Commands -----------------------------------------------------------------------------
            commands = {
                # Pad name: (DFI name,   Pad type (required or optional))
                "reset_n" : ("reset_n", "optional"),
                "cs_n"    : ("cs_n",    "optional"),
                "a"       : ("address", "required"),
                "ba"      : ("bank"   , "required"),
                "ras_n"   : ("ras_n"  , "required"),
                "cas_n"   : ("cas_n"  , "required"),
                "we_n"    : ("we_n"   , "required"),
                "cke"     : ("cke"    , "optional"),
                "odt"     : ("odt"    , "optional"),
            }
            for pad_name, (dfi_name, pad_type) in commands.items():
                pad = getattr(pads, pad_name, None)
                if (pad is None):
                    if (pad_type == "required"):
                        raise ValueError(f"DRAM pad {pad_name} required but not found in pads.")
                    continue
                for i in range(len(pad)):
                    if cmd_gearing == "x2":
                        pad_oddrx2f = Signal()
                        self.specials += Instance("ODDRX2F",
                            i_RST  = io_rst,
                            i_SCLK = ClockSignal("sys"),
                            i_ECLK = ClockSignal("sys2x"),
                            **{f"i_D{n}": getattr(dfi.phases[n//2], dfi_name)[i] for n in range(4)},
                            o_Q    = pad_oddrx2f
                        )
                    else:
                        phase1_d    = Signal(reset_less=True)
                        pad_oddrx1f = Signal()
                        self.sync += phase1_d.eq(getattr(dfi.phases[1], dfi_name)[i])
                        self.specials += Instance("ODDRX1F",
                            i_RST  = io_rst,
                            i_SCLK = ClockSignal("sys"),
                            i_D0   = phase1_d,
                            i_D1   = getattr(dfi.phases[0], dfi_name)[i],
                            o_Q    = pad_oddrx1f
                        )
                    self.specials += Instance("DELAYG",
                        p_DEL_VALUE = cmd_delay,
                        i_A         = pad_oddrx2f if cmd_gearing == "x2" else pad_oddrx1f,
                        o_Z         = pad[i]
                    )

        # DQS/DM/DQ --------------------------------------------------------------------------------
        dq_oe         = Signal()
        dqs_re        = Signal()
        dqs_oe        = Signal()
        dqs_postamble = Signal()
        dqs_preamble  = Signal()
        for i in range(databits//8):
            # DQSBUFM
            dqs_i    = Signal()
            dqsr90   = Signal()
            dqsw270  = Signal()
            dqsw     = Signal()
            rdpntr   = Signal(3)
            wrpntr   = Signal(3)
            rdly     = Signal(3)
            burstdet = Signal()
            self.sync += [
                If(self._dly_sel.storage[i] & rdly_dq_rst, rdly.eq(0)),
                If(self._dly_sel.storage[i] & rdly_dq_inc, rdly.eq(rdly + 1))
            ]
            self.specials += Instance("DQSBUFM",
                p_DQS_LI_DEL_ADJ = "MINUS",
                p_DQS_LI_DEL_VAL = 1,
                p_DQS_LO_DEL_ADJ = "MINUS",
                p_DQS_LO_DEL_VAL = 4,
                # Clocks / Reset
                i_RST            = io_rst,
                i_SCLK           = ClockSignal("sys"),
                i_ECLK           = ClockSignal("sys2x"),
                i_DDRDEL         = self.init.delay,
                i_PAUSE          = self.init.pause | self._dly_sel.storage[i],

                # Control
                # Assert LOADNs to use DDRDEL control
                i_RDLOADN        = 0,
                i_RDMOVE         = 0,
                i_RDDIRECTION    = 1,
                i_WRLOADN        = 0,
                i_WRMOVE         = 0,
                i_WRDIRECTION    = 1,

                # Reads (generate shifted DQS clock for reads)
                i_READ0          = dqs_re,
                i_READ1          = dqs_re,
                **{f"i_READCLKSEL{n}": rdly[n] for n in range(3)},
                i_DQSI           = dqs_i,
                o_DQSR90         = dqsr90,
                **{f"o_RDPNTR{n}": rdpntr[n] for n in range(3)},
                **{f"o_WRPNTR{n}": wrpntr[n] for n in range(3)},
                o_DATAVALID      = self.datavalid[i],
                o_BURSTDET       = burstdet,

                # Writes (generate shifted ECLK clock for writes)
                o_DQSW270        = dqsw270,
                o_DQSW           = dqsw
            )
            # BURSTDET is asynchronous to SCLK (DQS domain): resynchronize it before the edge
            # detection, otherwise the edge can be seen by burstdet_d but missed by burstdet_seen
            # (depending on the routing), and read leveling then finds no window on this module.
            burstdet_r = Signal()
            burstdet_d = Signal()
            self.specials += MultiReg(burstdet, burstdet_r)
            self.sync += [
                burstdet_d.eq(burstdet_r),
                If(burstdet_clr,  self._burstdet_seen.status[i].eq(0)),
                If(burstdet_r & ~burstdet_d, self._burstdet_seen.status[i].eq(1)),
            ]

            # DQS ----------------------------------------------------------------------------------
            dqs      = Signal()
            dqs_oe_n = Signal()
            self.specials += [
                Instance("ODDRX2DQSB",
                    i_RST  = io_rst,
                    i_SCLK = ClockSignal("sys"),
                    i_ECLK = ClockSignal("sys2x"),
                    i_DQSW = dqsw,
                    **{f"i_D{n}": (0b1010 >> n) & 0b1 for n in range(4)},
                    o_Q    = dqs
                ),
                Instance("TSHX2DQSA",
                    i_RST  = io_rst,
                    i_SCLK = ClockSignal("sys"),
                    i_ECLK = ClockSignal("sys2x"),
                    i_DQSW = dqsw,
                    i_T0   = ~(dqs_oe | dqs_postamble),
                    i_T1   = ~(dqs_oe | dqs_preamble),
                    o_Q    = dqs_oe_n
                ),
                Tristate(pads.dqs_p[i], dqs, ~dqs_oe_n, dqs_i)
            ]

            # DM -----------------------------------------------------------------------------------
            if with_dm:
                dm_o_data       = Signal(8)
                dm_o_data_d     = Signal(8, reset_less=True) # Write data: DM sampled on writes.
                dm_o_data_muxed = Signal(4, reset_less=True)
                for n in range(8):
                    self.comb += dm_o_data[n].eq(dfi.phases[n//4].wrdata_mask[n%4*databits//8+dm_remapping.get(i, i)])
                self.sync += dm_o_data_d.eq(dm_o_data)
                dm_bl8_cases = {}
                dm_bl8_cases[0] = dm_o_data_muxed.eq(dm_o_data[:4])
                dm_bl8_cases[1] = dm_o_data_muxed.eq(dm_o_data_d[4:])
                self.sync += Case(bl8_chunk, dm_bl8_cases)
                self.specials += Instance("ODDRX2DQA",
                    i_RST     = io_rst,
                    i_SCLK    = ClockSignal("sys"),
                    i_ECLK    = ClockSignal("sys2x"),
                    i_DQSW270 = dqsw270,
                    **{f"i_D{n}": dm_o_data_muxed[n] for n in range(4)},
                    o_Q       = pads.dm[i]
                )
            else:
                # DM-less configurations require full-width writes.
                self.comb += pads.dm[i].eq(0)

            # DQ -----------------------------------------------------------------------------------
            for j in range(8*i, 8*(i+1)):
                dq_o            = Signal()
                dq_i            = Signal()
                dq_oe_n         = Signal()
                dq_i_delayed    = Signal()
                dq_i_data       = Signal(8)
                dq_o_data       = Signal(8)
                dq_o_data_d     = Signal(8, reset_less=True) # Write data: DQ only driven on writes.
                dq_o_data_muxed = Signal(4, reset_less=True)
                for n in range(8):
                    self.comb += dq_o_data[n].eq(dfi.phases[n//4].wrdata[n%4*databits+j])
                self.sync += dq_o_data_d.eq(dq_o_data)
                dq_bl8_cases = {}
                dq_bl8_cases[0] = dq_o_data_muxed.eq(dq_o_data[:4])
                dq_bl8_cases[1] = dq_o_data_muxed.eq(dq_o_data_d[4:])
                self.sync += Case(bl8_chunk, dq_bl8_cases)
                self.specials += [
                    Instance("ODDRX2DQA",
                        i_RST     = io_rst,
                        i_SCLK    = ClockSignal("sys"),
                        i_ECLK    = ClockSignal("sys2x"),
                        i_DQSW270 = dqsw270,
                        **{f"i_D{n}": dq_o_data_muxed[n] for n in range(4)},
                        o_Q       = dq_o
                    )
                ]
                dq_i_bitslip = BitSlip(4,
                    rst    = self._dly_sel.storage[i] & rdly_dq_bitslip_rst,
                    slp    = self._dly_sel.storage[i] & rdly_dq_bitslip,
                    cycles = 1)
                self.submodules += dq_i_bitslip
                self.specials += [
                    Instance("DELAYG",
                        p_DEL_MODE = "DQS_ALIGNED_X2",
                        i_A        = dq_i,
                        o_Z        = dq_i_delayed
                    ),
                    Instance("IDDRX2DQA",
                        i_RST     = io_rst,
                        i_SCLK    = ClockSignal("sys"),
                        i_ECLK    = ClockSignal("sys2x"),
                        i_DQSR90  = dqsr90,
                        **{f"i_RDPNTR{n}": rdpntr[n] for n in range(3)},
                        **{f"i_WRPNTR{n}": wrpntr[n] for n in range(3)},
                        i_D       = dq_i_delayed,
                        **{f"o_Q{n}": dq_i_bitslip.i[n] for n in range(4)},
                    )
                ]
                dq_i_bitslip_o_d = Signal(4, reset_less=True) # Read data: with rddata_valid.
                self.sync += dq_i_bitslip_o_d.eq(dq_i_bitslip.o)
                self.comb += dq_i_data.eq(Cat(dq_i_bitslip_o_d, dq_i_bitslip.o))
                for n in range(8):
                    self.comb += dfi.phases[n//4].rddata[n%4*databits+j].eq(dq_i_data[n])
                self.specials += [
                    Instance("TSHX2DQA",
                        i_RST     = io_rst,
                        i_SCLK    = ClockSignal("sys"),
                        i_ECLK    = ClockSignal("sys2x"),
                        i_DQSW270 = dqsw270,
                        i_T0      = ~dq_oe,
                        i_T1      = ~dq_oe,
                        o_Q       = dq_oe_n,
                    ),
                    Tristate(pads.dq[j], dq_o, ~dq_oe_n, dq_i)
                ]

        # Read Control Path ------------------------------------------------------------------------
        rdtap = cl_sys_latency

        # Creates a delay line of read commands coming from the DFI interface. The taps are used to
        # control DQS read (internal read pulse of the DQSBUF) and the output of the delay is used
        # signal a valid read data to the DFI interface.
        #
        # The DQS read must be asserted for 2 sys_clk cycles before the read data is coming back from
        # the DRAM (see 6.2.4 READ Pulse Positioning Optimization of FPGA-TN-02035-1.2)
        #
        # The read data valid is asserted for 1 sys_clk cycle when the data is available on the DFI
        # interface, the latency is the sum of the ODDRX2DQA, CAS, IDDRX2DQA latencies.
        rddata_en = TappedDelayLine(
            signal = reduce(or_, [dfi.phases[i].rddata_en for i in range(nphases)]),
            ntaps  = self.settings.read_latency
        )
        self.submodules += rddata_en

        self.comb += [phase.rddata_valid.eq(rddata_en.output) for phase in dfi.phases]
        self.comb += dqs_re.eq(rddata_en.taps[rdtap] | rddata_en.taps[rdtap + 1])

        # Write Control Path -----------------------------------------------------------------------
        wrtap = cwl_sys_latency

        # Create a delay line of write commands coming from the DFI interface. This taps are used to
        # control DQ/DQS tristates and to select write data of the DRAM burst from the DFI interface.
        # The PHY is operating in halfrate mode (so provide 4 datas every sys_clk cycles: 2x for DDR,
        # 2x for halfrate) but DDR3 requires a burst of 8 datas (BL8) for best efficiency. Writes are
        # then performed in 2 sys_clk cycles and data needs to be selected for each cycle.
        wrdata_en = TappedDelayLine(
            signal = reduce(or_, [dfi.phases[i].wrdata_en for i in range(nphases)]),
            ntaps  = wrtap + 4
        )
        self.submodules += wrdata_en

        self.comb += dq_oe.eq(wrdata_en.taps[wrtap] | wrdata_en.taps[wrtap + 1])
        self.comb += bl8_chunk.eq(wrdata_en.taps[wrtap])
        self.comb += dqs_oe.eq(dq_oe)

        # Write DQS Postamble/Preamble Control Path ------------------------------------------------
        # Generates DQS Preamble 1 cycle before the first write and Postamble 1 cycle after the last
        # write. During writes, DQS tristate is configured as output for at least 4 sys_clk cycles:
        # 1 for Preamble, 2 for the Write and 1 for the Postamble.
        self.comb += dqs_preamble.eq( wrdata_en.taps[wrtap - 1]  & ~wrdata_en.taps[wrtap + 0])
        self.comb += dqs_postamble.eq(wrdata_en.taps[wrtap + 2]  & ~wrdata_en.taps[wrtap + 1])

# sys <-> sys2x Rate Crossing (1:4) ----------------------------------------------------------------

class RateCrossing(Module, AutoCSR):
    """sys <-> sys2x crossing for the DFI rate converter (ratio 2), robust to the sys/sys2x skew.

    The default Serializer/Deserializer sample each sys word on both sys2x edges of the sys cycle
    (combinational slice selection). With the ECP5 CLKDIVF clocks, one of them is either on the
    sys edge (hold race) or a quarter sys period after it (depending on the CLKDIVF division
    phases), and nextpnr does not check these cross-domain paths: the DRAM only works with some
    placements. Here each sys word is captured once per sys cycle into sys2x registers, on the
    sys2x edge selected by `rate.sel` (the one furthest from the sys edges), and each read word is
    assembled in sys2x on that same edge then taken by sys half a sys period later. `rate.shift`
    (sys2x cycles, 0-3) aligns the read words (runtime read latency adjustment).

    `sel`/`shift` must be found by the DRAM init software (with the CLKDIVF phases, which change at
    each init sequence): DFII read leveling passes for the right `sel` and read word pairing (shift
    bit 0), then a controller write/read check (e.g. BIST) passes for the right `shift`.
    """
    def __init__(self, clk="sys2x"):
        self.rate = CSRStorage(fields=[
            CSRField("sel",   size=1, offset=0, description="sys2x capture edge (0/1)."),
            CSRField("shift", size=2, offset=1, description="Read word alignment (sys2x cycles)."),
        ])
        self.clk   = clk
        self.ph    = Signal()
        self.sel   = self.rate.fields.sel
        self.shift = self.rate.fields.shift

        # # #

        sync = getattr(self.sync, clk)
        sync += self.ph.eq(~self.ph)

    def serializer_cls(self):
        rate = self
        class RateSerializer(Module):
            LATENCY = 1
            def __init__(self, clkdiv, clk, i_dw, o_dw, i=None, o=None, **kwargs):
                assert i_dw == 2*o_dw and clk == rate.clk
                self.i = i = Signal(i_dw) if i is None else i
                self.o = o = Signal(o_dw) if o is None else o

                # # #

                i_d = Signal(i_dw)
                hi  = Signal(o_dw)
                sync_div = getattr(self.sync, clkdiv)
                sync     = getattr(self.sync, clk)
                sync_div += i_d.eq(i)
                sync += [
                    If(rate.ph == rate.sel,
                        o.eq(i_d[:o_dw]),
                        hi.eq(i_d[o_dw:]),
                    ).Else(
                        o.eq(hi),
                    )
                ]
        return RateSerializer

    def deserializer_cls(self):
        rate = self
        class RateDeserializer(Module):
            LATENCY = 3 # Max: `shift` delays less.
            def __init__(self, clkdiv, clk, i_dw, o_dw, i=None, o=None, **kwargs):
                assert o_dw == 2*i_dw and clk == rate.clk
                self.i = i = Signal(i_dw) if i is None else i
                self.o = o = Signal(o_dw) if o is None else o

                # # #

                p1     = Signal(i_dw)
                p2     = Signal(i_dw)
                word   = Signal(o_dw)
                word_d = Signal(o_dw)
                sync_div = getattr(self.sync, clkdiv)
                sync     = getattr(self.sync, clk)
                sync += [
                    p1.eq(i),
                    p2.eq(p1),
                    If(rate.ph == rate.sel,
                        word.eq(Mux(rate.shift[0], Cat(p2, p1), Cat(p1, i))),
                    )
                ]
                sync_div += [
                    word_d.eq(word),
                    o.eq(Mux(rate.shift[1], word_d, word)),
                ]
        return RateDeserializer

# ECP5 DDR PHY with higher MC:PHY ratio ------------------------------------------------------------

def ecp5ddrphy_with_ratio(ratio=2, phy_cls=ECP5DDRPHY, serdes_reset_cnt=0, io_rst_init=True,
    rate_crossing=False):
    """Generate an ECP5DDRPHY class behind a DFIRateConverter (MC:PHY frequency ratio).

    With ratio=2 (1:4 MC:DRAM clocks), the controller runs in `sys` (4 DFI phases), the PHY logic
    (SCLK) in `sys2x` and the DDR edge clock (ECLK) in `sys4x`, allowing DDR3-800 with a ~100MHz
    controller. The CRG must provide `sys4x` (ECLKSYNCB) and `sys2x` (CLKDIVF) with `sys` phase
    aligned to `sys2x` (for example a second ECLKSYNCB/CLKDIVF from the same PLL output at 2x sys),
    and connect `phy.init.stop`/`phy.init.reset` to the `sys4x` ECLKSYNCB stop / CLKDIVF reset as
    for the 1:2 PHY.

    Validated on hardware:
    - Default serializers: LFE5UM5G-85F, MT41K256M16, DDR3-600 (ECPIX-5, BIOS read leveling +
      memtest): the generic DFIRateConverter read latency estimate is exact, and the PHY consumes
      the write data one controller cycle after the generic write latency estimate (see
      test_write_beats_1_4/test_read_latency_1_4, matching the fabric simulations).
    - `rate_crossing`: LFE5U-25F, MT41K64M16, DDR3-594 and DDR3-700 (Cam Link 4K): the controller
      read latency is one cycle lower than the estimate with the maximum RateCrossing deserializer
      latency (its runtime `shift` aligns the read words at init).

    `io_rst_init` (default): IO gearing reset from the init sequence (see ECP5DDRPHY), needed at
    1:4 on hardware (DRAM dead on ~1 of 5 placements with the sys reset).

    `rate_crossing`: sys <-> sys2x crossing through `RateCrossing` (robust to the placement, see
    RateCrossing) instead of the default serializers, with a `rate` CSR (`sel`/`shift`) that the
    DRAM init software must search (not done by the LiteX BIOS yet).
    """
    def make_wrapper_cls(**converter_kwargs):
        return DFIRateConverter.phy_wrapper(
            phy_cls          = phy_cls,
            ratio            = ratio,
            phy_attrs        = ["init", "datavalid"],
            clock_mapping    = {"sys": f"sys{ratio}x", "sys2x": f"sys{2*ratio}x", "sys2x_ck": f"sys{2*ratio}x_ck"},
            serdes_reset_cnt = serdes_reset_cnt,
            **converter_kwargs,
        )
    wrapper_cls = None if rate_crossing else make_wrapper_cls()

    def wrapper(*args, **kwargs):
        sys_clk_freq = kwargs.pop("sys_clk_freq", 100e6)
        kwargs.setdefault("io_rst_init", io_rst_init)
        cls = wrapper_cls
        if rate_crossing:
            # One RateCrossing per PHY: its serializers use its `rate` CSR.
            assert ratio == 2
            rate = RateCrossing(clk=f"sys{ratio}x")
            cls  = make_wrapper_cls(serializer=rate.serializer_cls(), deserializer=rate.deserializer_cls())
        phy = cls(*args, sys_clk_freq=ratio*sys_clk_freq, **kwargs)
        if rate_crossing:
            phy.submodules.rate = rate
            phy.get_csrs = lambda: phy.phy.get_csrs() + rate.get_csrs()
            # Read latency: generic estimate (with the maximum RateCrossing deserializer latency,
            # its `shift` aligns the read words at init) minus one controller cycle (hardware).
            phy.settings.read_latency -= 1
        else:
            # Default serializers: the PHY consumes the write data one controller cycle after the
            # generic estimate (fabric simulation, see test_write_beats_1_4; BIOS memtest only
            # passes with it on hardware). The read estimate is correct as is (rddata_valid at
            # exactly read_latency in fabric simulation, see test_read_latency_1_4).
            phy.settings.write_latency += 1
        return phy

    return wrapper
