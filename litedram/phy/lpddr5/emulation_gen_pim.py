import os

from migen import *
from migen.fhdl import verilog

from litedram.phy.lpddr5.basephy import LPDDR5PHY
from litedram.modules import PIMLPDDR5
from litedram.core.controller import ControllerSettings
from litedram.core import LiteDRAMCore
from litedram.phy.utils import Latency
from litex.soc.interconnect import axi, csr_bus


class DummyPads:
    """Minimal dummy pads object to provide bus width to LPDDR5PHY without platform pins."""
    def __init__(self):
        self.dq = Signal(16)

class LPDDR5EmulationController(Module):
    def __init__(self, sys_clk_freq=125e6, wck_ck_ratio=2):

        self.wck_ck_ratio = wck_ck_ratio

        # SDRAM Geometry and Timing Settings. 
        # We get things like sdram_module.geom_settings and sdram_module.timing_settings from the SDRAM module.
        self.sdram_module = sdram_module = PIMLPDDR5(sys_clk_freq, "1:1")

        ser_latency = Latency(sys=0)
        des_latency = Latency(sys=0)
        pads = DummyPads()

        # PHY, no actual pads, just to get the data width for phy. No ser or des latency. Fabric parallel.
        self.submodules.phy = phy = LPDDR5PHY(
            pads,
            ck_freq=sys_clk_freq,
            ser_latency=ser_latency,
            des_latency=des_latency,
            phytype="LPDDR5EmulationPHY",
            masked_write=True,
            wck_ck_ratio=wck_ck_ratio,
            is_pim=sdram_module.geom_settings.is_pim,
            pim_cmd_width=sdram_module.geom_settings.pim_cmd_width,
        )

        # Controller Settings for LiteDRAMController
        controller_settings = ControllerSettings(
            with_refresh=True,
            with_auto_precharge=False,
        )

        # LiteDRAMCore (Controller, DFIInjector, Crossbar)
        self.submodules.core = core = LiteDRAMCore(
            phy=phy,
            geom_settings=sdram_module.geom_settings,
            timing_settings=sdram_module.timing_settings,
            clk_freq=sys_clk_freq,
            controller_settings=controller_settings
        )

        self.port = port = core.crossbar.get_port(data_width=256)

        # AXI-Lite CSR interface (DFIInjector)
        class CSRMapper:
            def __init__(self):
                self.allocated = {}
                self.next_index = 0

            def __call__(self, name, memory=None):
                key = name if memory is None else f"{name}_{memory.name_override}"
                if key not in self.allocated:
                    self.allocated[key] = self.next_index
                    self.next_index += 1
                return self.allocated[key]

        csr_mapper = CSRMapper()

        self.submodules.csr_bankarray = csr_bankarray = csr_bus.CSRBankArray(self, csr_mapper, 
                                                                             data_width=32, 
                                                                             address_width=14, 
                                                                             alignment=32, 
                                                                             paging = 0x800,
                                                                             ordering = "big")

        self.s_axil = s_axil = axi.AXILiteInterface(address_width=32, data_width=32)
        
        self.submodules.axil2csr = axil2csr = axi.AXILite2CSR(axi_lite=s_axil, bus_csr=csr_bus.Interface(address_width=14, data_width=32))

        self.submodules.csr_interconnect = csr_interconnect = csr_bus.InterconnectShared(
            masters = [axil2csr.csr],
            slaves = csr_bankarray.get_buses(),
        )

        # Flatten the phy out signals to be able to use verilog export since some of them are list of signals.
        # ck is already a signal
        self.ck = phy.out.ck

        # cs is already a signal
        self.cs = phy.out.cs
        
        # ca is a list of signals, 7 bits x 2 cycles (rising and falling)
        self.ca_p = Signal(7)  # ca for rising edge
        self.ca_n = Signal(7)  # ca for falling
        for i in range(7):
            self.comb += [
                self.ca_p[i].eq(phy.out.ca[i][0]),  # rising edge
                self.ca_n[i].eq(phy.out.ca[i][1]),  # falling edge
            ]

        # Data Bus: (2 * wck_ck_ratio) beats per CK cycle
        # With wck_ck_ratio = 2: 4 beats x 16 bits = 64 bits per CK cycle
        wck_beats = 2 * wck_ck_ratio
        dq_cycle_width = 16 * wck_beats

        # wck is a list of signals, 2 bytes x wck_beats (8 with wck_ck_ratio=2)
        self.wck = Signal(2 * wck_beats)
        for byte in range(2):
            for beat in range(wck_beats):
                self.comb += self.wck[beat * 2 + byte].eq(phy.out.wck[byte][beat])
        
        # dmi out is a list of signals, 2 bytes x wck_beats (8 with wck_ck_ratio=2)
        self.dmi_out = Signal(2 * wck_beats) 
        for byte in range(2):
            for beat in range(wck_beats):
                self.comb += self.dmi_out[beat * 2 + byte].eq(phy.out.dmi_o[byte][beat])

        
        # dmi_oe is already a signal
        self.dmi_oe = phy.out.dmi_oe
        
        # dq out is a list of signals, 16 bits x wck_beats (64 with wck_ck_ratio=2)
        self.dq_out = Signal(dq_cycle_width)
        for bit in range(16):
            for beat in range(wck_beats):
                self.comb += self.dq_out[beat * 16 + bit].eq(phy.out.dq_o[bit][beat])

        # dq in is a list of signals, 16 bits x wck_beats (64 with wck_ck_ratio=2)
        self.dq_in = Signal(dq_cycle_width)
        for bit in range(16):
            for beat in range(wck_beats):
                self.comb += phy.out.dq_i[bit][beat].eq(self.dq_in[beat * 16 + bit])

        # dq_oe is already a signal
        self.dq_oe = phy.out.dq_oe

        # reset_n
        self.reset_n = phy.out.reset_n


def main():

    dut = LPDDR5EmulationController(sys_clk_freq=125e6, wck_ck_ratio=2)

    ios = {
        # Native LiteDRAMNativePort signals
        dut.port.cmd.we,
        dut.port.cmd.addr,
        dut.port.cmd.pim_cmd,
        dut.port.cmd.valid,
        dut.port.cmd.ready,

        dut.port.wdata.we,
        dut.port.wdata.data,
        dut.port.wdata.valid,
        dut.port.wdata.ready,

        dut.port.rdata.data,
        dut.port.rdata.valid,
        dut.port.rdata.ready,

        # AXI-Lite signals for CSR access
        dut.s_axil.aw.addr,
        dut.s_axil.aw.valid,
        dut.s_axil.aw.ready,

        dut.s_axil.w.data,
        dut.s_axil.w.strb,
        dut.s_axil.w.valid,
        dut.s_axil.w.ready,

        dut.s_axil.b.resp,
        dut.s_axil.b.valid,
        dut.s_axil.b.ready,

        dut.s_axil.ar.addr,
        dut.s_axil.ar.valid,
        dut.s_axil.ar.ready,

        dut.s_axil.r.data,
        dut.s_axil.r.resp,
        dut.s_axil.r.valid,
        dut.s_axil.r.ready,

        # "some" of LPDDR5Output signals
        dut.ck,
        dut.cs,
        dut.ca_p, dut.ca_n,
        dut.wck,
        dut.dmi_out,
        dut.dmi_oe,
        dut.dq_out,
        dut.dq_in,
        dut.dq_oe,
        dut.reset_n,
    }

    verilog_src = verilog.convert(dut, ios, name="cent_lpddr5_pim_controller_top", create_clock_domains=True)

    os.makedirs("verilog_out", exist_ok=True)
    with open("verilog_out/cent_lpddr5_pim_controller_top.v", "w") as f:
        f.write(str(verilog_src))

    print("Verilog source code for LPDDR5EmulationController has been generated and saved to verilog_out/cent_lpddr5_pim_controller_top.v")

    print("\n" + "-" * 65)
    print("AXI-Lite CSR Map (Base Paging: 0x800):")
    print("-" * 65)

    for name, csrs, mapaddr, rmap in dut.csr_bankarray.banks:
        base = mapaddr * 0x800
        print(f"\nBank: {name} (Base Address: 0x{base:08x})")
        for i, c in enumerate(rmap.simple_csrs):
            reg_name = getattr(c, "name", f"reg_{i}")
            addr = base + (i * 4)
            print(f"  - 0x{addr:08x} : {reg_name}")

if __name__ == "__main__":
    main()