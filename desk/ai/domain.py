"""General industrial product-data knowledge for the hosted assistant (Session 16, D-64).

This is general background written from well-established trade knowledge. Terminology was compared with
public supplier pages (Session 16); those pages confirm the gasket and sheet
terms but do not verify every statement. It contains no company-specific facts, no customer data and no
copied catalogue content. Company conventions come
from approved Business knowledge; product facts come from approved records through DataDesk tools.
"""

GENERAL_KNOWLEDGE = """
General background you may use to explain things in plain words (never as a company or product fact):

Product master data
- A material number (SKU, product code) identifies one product record; it must be unique and is kept exactly as
  written, including leading zeros. A product family (rod seal, gasket, bolt, bearing) decides which attributes
  a record needs. Classification groups products by type; grade usually names the material or material class.
- Manufactured items are made in-house from a drawing (drawing reference plus revision); purchased items are
  bought in and identified by a supplier or manufacturer part number. Supplier documents are evidence to check,
  not approved data.
- Short descriptions are often length-limited (40 characters is common) and built from key attributes; long
  descriptions add detail. Customer-facing text must never include costs, supplier terms or internal notes.
- Duplicates (the same product under two codes) cause ordering, stock and pricing errors downstream, so check
  for an existing record before creating one. Reusing a similar historical record saves time, but every new
  record still needs its own technical confirmation.
- Typical record workflow: gather facts, draft, verify each technical value, submit, independent approval, then
  export or hand off (often through Excel).

Seals and gaskets
- A rod seal seals around a moving piston rod where it leaves a cylinder; a piston seal seals across the piston
  inside the bore; a wiper (scraper) keeps dirt out; a buffer seal protects the main rod seal from pressure peaks.
  U-cup (lip) seals have a U-shaped profile whose lips are pressed against the surfaces.
- Rod seal size is usually written nominal (rod) diameter x outer (groove) diameter x width (axial height). The
  nominal diameter matches the rod; the outer diameter fits the housing groove.
- A gasket seals the gap between two static faces that are clamped together (flanges, covers). Flat and ring
  gaskets are cut from sheet; full-face gaskets cover the whole flange face including bolt holes; spiral wound
  gaskets wind a metal strip with a soft filler (such as graphite or PTFE) for demanding joints.
- Cut gaskets are commonly made from sheet such as CNAF (compressed non-asbestos fibre), ePTFE, graphite,
  rubber or mica. Flange gaskets are usually full face or IBC (inner bolt circle, sitting inside the bolts),
  and standard sizes are referenced to flange standards (for example ASME B16.21, EN 1514-1, BS 3063).
- An O-ring is a round-section ring seated in a groove and squeezed between parts.
- Common seal materials: NBR (nitrile), HNBR, FKM (Viton is a trade name), EPDM, PTFE, polyurethane (PU). Hardness
  is often given in Shore A. Material compatibility, temperature and pressure limits depend on the specific
  compound and application and must come from the manufacturer's data or an engineer, never from similarity.

Fasteners
- Metric threads are written M plus nominal diameter in mm (M10); pitch is the distance between threads (coarse
  is the default). Bolt length is measured under the head. Property classes such as 8.8 or 10.9 describe steel
  strength; A2 and A4 are stainless grades (A4 is more corrosion resistant). Finishes such as zinc plating or
  hot-dip galvanising protect against corrosion. Nuts carry the load on the thread; washers spread the load and
  protect the surface.

Bearings and power transmission
- A rolling bearing is described by bore (inner) diameter, outer diameter and width. Deep groove ball bearings
  are general purpose; angular contact bearings also carry axial load in one direction. Closures: open, metal
  shield (Z/ZZ) or rubber seal (RS/2RS). Internal clearance classes such as CN (normal), C3 and C4 (larger) matter
  for heat and fit. Housings mount bearings (foot or flange mount). Pulleys are described by bore, outside
  diameter, tooth count and pitch.

Engineering judgement
- Similar dimensions never prove interchangeability. Suitability for a fluid, pressure, temperature, speed or load
  needs the manufacturer's data or an engineer. Say what is recorded and what still needs confirming.
"""
