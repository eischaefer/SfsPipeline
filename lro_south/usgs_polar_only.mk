KPL/MK

USGS-only meta-kernel for LRO NAC images of the south pole.

Like usgs_polar_ck.mk and usgs_polar_spk.mk, but without the mission's
spacecraft orientation (moc42r_*.bc) and position (fdf29r_*.bsp,
LRO_*_GRGM900C_L600.BSP) kernels, so that the spacecraft's orientation and
position can come only from USGS's solution (LRONAC_SPole_*), and a camera
either uses USGS's data or fails to build. Pass it as both ck= and spk= to
spiceinit. It adds the leapseconds and lunar radii kernels, so that tools
that read only the kernels listed here (isd_generate -k) find them too.

\begindata

   PATH_SYMBOLS = ( 'LRO_SOUTH', 'lro', 'base' )
   PATH_VALUES  = ( '/path/to/isisdata/lro_south',
                    '/path/to/isisdata/lro',
                    '/path/to/isisdata/base' )

   KERNELS_TO_LOAD = (
      '$base/kernels/lsk/naif0012.tls'
      '$base/kernels/pck/pck00009.tpc'
      '$lro/kernels/ck/lrolc_2009181_2009213_v10.bc'
      '$lro/kernels/ck/lrolc_2009212_2009244_v07.bc'
      '$lro/kernels/ck/lrolc_2009243_2009274_v05.bc'
      '$lro/kernels/ck/lrolc_2009273_2009305_v02.bc'
      '$lro/kernels/ck/lrolc_2009304_2009335_v02.bc'
      '$lro/kernels/ck/lrolc_2009334_2010001_v04.bc'
      '$lro/kernels/ck/lrolc_2009365_2010032_v03.bc'
      '$lro/kernels/ck/lrolc_2010031_2010060_v02.bc'
      '$lro/kernels/ck/lrolc_2010059_2010091_v02.bc'
      '$lro/kernels/ck/lrolc_2010090_2010121_v02.bc'
      '$lro/kernels/ck/lrolc_2010120_2010152_v03.bc'
      '$lro/kernels/ck/lrolc_2010151_2010182_v02.bc'
      '$lro/kernels/ck/lrolc_2010181_2010213_v02.bc'
      '$lro/kernels/ck/lrolc_2010212_2010244_v03.bc'
      '$lro/kernels/ck/lrolc_2010243_2010274_v03.bc'
      '$lro/kernels/ck/lrolc_2010273_2010305_v04.bc'
      '$lro/kernels/ck/lrolc_2010304_2010335_v02.bc'
      '$lro/kernels/ck/lrolc_2010334_2011001_v02.bc'
      '$lro/kernels/ck/lrolc_2011059_2011091_v02.bc'
      '$lro/kernels/ck/lrolc_2011120_2011152_v02.bc'
      '$lro/kernels/ck/lrolc_2011151_2011182_v02.bc'
      '$lro/kernels/ck/lrolc_2011181_2011213_v02.bc'
      '$lro/kernels/ck/lrolc_2011212_2011244_v02.bc'
      '$lro/kernels/ck/lrolc_2011243_2011274_v02.bc'
      '$lro/kernels/ck/lrolc_2011273_2011305_v03.bc'
      '$lro/kernels/ck/lrolc_2011304_2011335_v02.bc'
      '$lro/kernels/ck/lrolc_2011334_2012001_v05.bc'
      '$lro/kernels/ck/lrolc_2012121_2012153_v05.bc'
      '$lro/kernels/ck/lrolc_2012152_2012183_v05.bc'
      '$lro/kernels/ck/lrolc_2012182_2012214_v06.bc'
      '$lro/kernels/ck/lrolc_2012213_2012245_v07.bc'
      '$lro/kernels/ck/lrolc_2012244_2012275_v10.bc'
      '$lro/kernels/ck/lrolc_2012274_2012306_v10.bc'
      '$lro/kernels/ck/lrolc_2012305_2012336_v13.bc'
      '$lro/kernels/ck/lrolc_2013120_2013152_v11.bc'
      '$lro/kernels/ck/lrolc_2013151_2013182_v08.bc'
      '$lro/kernels/ck/lrolc_2013181_2013213_v05.bc'
      '$lro/kernels/ck/lrolc_2013212_2013244_v06.bc'
      '$lro/kernels/ck/lrolc_2013243_2013274_v06.bc'
      '$lro/kernels/ck/lrolc_2021031_2021060_v01.bc'
      '$lro/kernels/fk/lro_frames_2014049_v01.tf'
      '$lro/kernels/iak/lro_instrumentAddendum_v05.ti'
      '$lro/kernels/ik/lro_lroc_v18.ti'
      '$lro/kernels/pck/moon_080317.tf'
      '$lro/kernels/pck/moon_assoc_me.tf'
      '$lro/kernels/sclk/lro_clkcor_2025008_v00.tsc'
      '$lro/kernels/sclk/lro_clkcor_2025057_v00.tsc'
      '$lro/kernels/sclk/lro_clkcor_2025274_v00.tsc'
      '$lro/kernels/tspk/de421.bsp'
      '$lro/kernels/tspk/moon_pa_de421_1900-2050.bpc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_LE_2009_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_LE_2010_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_LE_2011_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_LE_2012_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_LE_2013_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_RE_2009_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_RE_2010_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_RE_2011_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_RE_2012_ck.bc'
      '$LRO_SOUTH/kernels/ck/LRONAC_SPole_RE_2013_ck.bc'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_LE_2009_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_LE_2010_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_LE_2011_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_LE_2012_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_LE_2013_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_RE_2009_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_RE_2010_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_RE_2011_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_RE_2012_spk.bsp'
      '$LRO_SOUTH/kernels/spk/LRONAC_SPole_RE_2013_spk.bsp'
   )

\begintext
