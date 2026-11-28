# Optional FH4 modules

These modules are separate from the vehicle importer. Each will have its own opt-in settings, compatibility check, evidence report, deployment receipt and rollback. Target the local offline FH4 Steam build first. The pilot vehicle package has no dependency on these modules.

## Photo Mode

Start with an archive-only trial of the world camera's cylinder radius, ceiling/floor and height settings. Preserve the showroom camera profile. Compare a fixed route and camera pose with the stock settings. Verify whether collision and terrain height enforcement remain after widening the configured bounds. If needed, qualify the FH4 world camera's restriction path on the exact build before introducing another mechanism. Test capture, reset, transitions into the showroom and return to driving.

## All Stock Rims

Scan `Data_Car.StockWheelID`, resolve every usable donor archive, and derive the four corner resources and optional AO from its Carbin. Include imported vehicles through the same lookup. Keep current stock restore behavior and use a separate selectable category. Verify the UI query, preview, installation, fitment, save/reload and missing-asset handling. Begin with single-mesh, staggered and mirrored stock sets plus one imported car.

The local Forza Motorsport Extra Options source (`src/core/stock_rims.cpp` and `src/games/fm6/stock_wheels.cpp`) confirms two distinct integration points on FM6. The menu joins `WheelCategories`, `WheelAnnotations`, `List_Wheels` and `Data_Car.StockWheelID`, with prices and part makers required by its stock filter. The model and AO normally resolve in different namespaces for a selectable rim and an OEM rim. For FH4, measure the corresponding schema and try mounting self-contained wheel archives in the native selectable-rim namespace. Resolve ownership by stock wheel ID and Carbin, since variants can share a donor. Treat existing saved tunes with a selected module rim as a rollback case. The FM6 binary hook and Azimuth launcher code are specific to their supported builds. This checkout has no Photo Mode, roof, or road signal implementation to use as a reference.

## Roof controls

Qualify native Portofino roof events and animation detail in free roam. Require a supported graph, known roof state or native toggle, the local player's stationary car, and gameplay input focus. Restore any temporary detail changes on completion or context loss. Test both roof states, repeated input, starting to move, menu entry and switching cars.

## Lamps and signals

Qualify the native local-car headlight override, then independently qualify left/right signal and hazard state. Keep one input state per current car, reset on ownership change and preserve automatic operation when the module is disabled. Test lamp materials and actual emitters across day/night transitions. Record asset coverage before claiming support per vehicle, including asymmetrical, retractable and missing lamps. Vehicles without matching lamp assets may respond to input without a visible signal.
