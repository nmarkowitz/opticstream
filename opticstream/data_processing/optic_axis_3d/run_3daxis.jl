#=
run_3daxis.jl

Two-view 3D optic axis of one slice from the acquisition's own en-face tile maps (OCTAcquisition_nm MapProcessor):
steps 2-6 of PSOCTRec's bin/run_linc_human_system_legacy.jl (stitch, register, 3D axis, DEC map, quick looks), with
the same calls and settings (system_type = "LincHumanSystem"). PSOCTRec is used unchanged. Called by opticstream's
fit-optic-axis-3d-slice flow (opticstream/flows/psoct/optic_axis_3d_flow.py), which finds the tiles through the
project's input naming, as the rest of the PS-OCT chain, and lists them in <job_dir>.
Ported from 3d_optic-axis_calc_test/octacq_linux/run_3daxis_from_octacq.jl; only the inputs differ.

Usage
    julia --project=<PSOCTRec folder> -t <threads> run_3daxis.jl <job_dir> <out_dir>

    <job_dir>/tiles.tsv     header "view  chunk  map  path", one line per tile map:
                            view   normal | tilted
                            chunk  1-based tile number in acquisition order (opticstream tile index + 1)
                            map    aip, mip, ret, ori, dn (required); surf (optional, quick looks only)
                            path   NIfTI tile map
    <job_dir>/settings.tsv  header "key  value": slice, tilt_deg_air, tissue_index, tilt_direction_deg,
                            orientation_units (degrees | radians), tiles_per_column_normal, tiles_per_column_tilted
    <out_dir>               output folder (created if needed)

Tile maps (OCTAcquisition_nm processed_* map -> map here):
    surface_finding -> surf  (the app's processed-depth row, row 0 = deepest: quick looks only)
    aip -> aip, mip -> mip   (10 log10 power over the app's en-face window)
    retardance -> ret        (degrees)
    biref -> dn              (slope of (90 - R)/360 * wavelength over the app's window; OctAcquisition SaveBirefringence)
    orientation -> ori       (degrees, or radians per orientation_units; circular mean with depth-drift correction
                              when the app has OrientationMethod = 1)

Tile grid: PSOCTRec's LincHumanSystem preset steps per view, with tiles_per_column from the project's grid
(acquisition.grid_size_y / grid_size_y_tilted); chunk k sits in column (k-1) div n, snake by columns.

Steps and outputs in <out_dir> (a step whose outputs exist is skipped):
    2. Stitch       stitch_linc_tiles (preset tile steps, linear blending; ori as angles)
                    stitched/<view>_{surf,aip,mip,ret,dn,ori}.nii.gz, stitched/<view>_tile_offsets.tsv
    3. Register     apply_psoct_registration, Tilted -> Normal
                    registration/reg_tilt1_coarse_logdn_fixedlin_*, registration/tilted_registered_{aip,dn,theta_deg}.nii.gz,
                    registration/stages/tilted_{0_none,1_coarse,2_final}_{aip,dn}.nii.gz
    4. 3D axis      reconstruct_fiber_orientation_3d -> fit3d/{theta_deg,alpha_deg,biref3d}.nii.gz (+ solver cache, images)
    5. DEC map      RGB3DAxis -> fit3d/<cache>_3daxis_jl.{jpg,tiff}
    6. Quick looks  quicklook/*.png (dec_decG.png: DEC colours weighted by biref3d)
    Log: logs/pipeline.log

Fit inputs (steps 3 and 4), as the legacy script: theta = -ori, NaN -> 0, dn smoothed by a Gaussian of sigma = 3 px; no masks.
=#

ENV["GKSwstype"] = "100"           # the solver draws preview plots: no display in a batch run
ENV["PSOCT_NO_DISPLAY"] = "1"      # registration: no image display

using PSOCTRec, NIfTI, ImageFiltering, ImageTransformations, CoordinateTransformations, LinearAlgebra
using Serialization, Statistics, Dates, Printf, FileIO, Colors
using PSOCTRec.FiberTracking.Registration: apply_psoct_registration, load_linc_registration_linear
using PSOCTRec.TissueMetrics: RGB3DAxis
using PSOCTRec.LincStitch: load_linc_stitch_steps

# ---------------------------------------------------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------------------------------------------------
length(ARGS) == 2 || error("usage: julia --project=<PSOCTRec> -t <threads> run_3daxis.jl <job_dir> <out_dir>")
const JOB_DIR, OUT_DIR = abspath(ARGS[1]), abspath(ARGS[2])

# Tab-separated rows after the header line.
read_tsv(path) = [split(l, '\t') for l in readlines(path)[2:end] if !isempty(strip(l))]

const SETTINGS = Dict(String(r[1]) => String(r[2]) for r in read_tsv(joinpath(JOB_DIR, "settings.tsv")))
setting(key) = haskey(SETTINGS, key) ? SETTINGS[key] : error("settings.tsv has no $key")

const SLICE = setting("slice")
const SYSTEM = "LincHumanSystem"
const VIEWS = ("normal", "tilted")
const MAPS = ("aip", "mip", "ret", "ori", "dn", "surf")
const REQUIRED_MAPS = ("aip", "mip", "ret", "ori", "dn")
const PX_MM = 0.01f0                                             # lateral px (10 um), for the NIfTI headers
const TILT_DEG = asind(sind(parse(Float64, setting("tilt_deg_air"))) / parse(Float64, setting("tissue_index")))
const TILT_DIRECTION_DEG = parse(Float64, setting("tilt_direction_deg"))
const ORI_RADIANS = setting("orientation_units") == "radians"
const TILES_PER_COLUMN = Dict(v => parse(Int, setting("tiles_per_column_$v")) for v in VIEWS)

# TILE_PATHS[view][map][chunk] = path
const TILE_PATHS = Dict(v => Dict(m => Dict{Int,String}() for m in MAPS) for v in VIEWS)
for r in read_tsv(joinpath(JOB_DIR, "tiles.tsv"))
    view, chunk, map, path = String(r[1]), parse(Int, r[2]), String(r[3]), String(r[4])
    (view in VIEWS && map in MAPS) || error("tiles.tsv: unknown view/map $view/$map")
    TILE_PATHS[view][map][chunk] = path
end

# Maps of a view: the required ones, plus surf when every tile has it.
function view_maps(view)
    chunks = keys(TILE_PATHS[view]["aip"])
    isempty(chunks) && error("tiles.tsv lists no $view tiles")
    for m in REQUIRED_MAPS
        Set(keys(TILE_PATHS[view][m])) == Set(chunks) || error("tiles.tsv: $view $m tiles do not match the aip tiles")
    end
    has_surf = Set(keys(TILE_PATHS[view]["surf"])) == Set(chunks)
    return has_surf ? MAPS : REQUIRED_MAPS
end

stitched_path(view, map) = joinpath(OUT_DIR, "stitched", "$(view)_$(map).nii.gz")
const REG_DIR, FIT_DIR = joinpath(OUT_DIR, "registration"), joinpath(OUT_DIR, "fit3d")
const LOG_FILE = joinpath(OUT_DIR, "logs", "pipeline.log")
const STAGE_DIR, QUICKLOOK_DIR = joinpath(REG_DIR, "stages"), joinpath(OUT_DIR, "quicklook")
const STAGES = ("0_none", "1_coarse", "2_final")

# ---------------------------------------------------------------------------------------------------------------------
# Small helpers (as in run_linc_human_system_legacy.jl)
# ---------------------------------------------------------------------------------------------------------------------
function log_line(msg)
    line = "$(Dates.format(now(), "yyyy-mm-dd HH:MM:SS"))  $msg"
    println(line)
    open(io -> println(io, line), LOG_FILE, "a")
end

read_map(path) = (a = Float32.(niread(path).raw); reshape(a, size(a, 1), size(a, 2)))
write_map(path, m) = niwrite(path, NIVolume(Float32.(m); voxel_size = (PX_MM, PX_MM, 1f0)))
nan_to_zero(a) = replace(a, NaN32 => 0f0)

finite_quantiles(a, q) = quantile(filter(isfinite, vec(a)), q)
scaled(a, lo, hi) = clamp.((a .- lo) ./ (hi - lo), 0f0, 1f0)
white_nan(c, x) = isfinite(x) ? c : oneunit(c)
save_gray_png(path, a) = save(path, white_nan.(Gray.(nan_to_zero(scaled(a, finite_quantiles(a, (0.01, 0.99))...))), a))

# Tile map in the units the legacy steps expect (ori in degrees).
function read_tile(view, map, chunk)
    a = read_map(TILE_PATHS[view][map][chunk])
    return map == "ori" && ORI_RADIANS ? rad2deg.(a) : a
end

# ---------------------------------------------------------------------------------------------------------------------
# Step 2. Stitch each view (fixed tile steps of the preset, linear blending)
# ---------------------------------------------------------------------------------------------------------------------
function stitch_view(view)
    maps = view_maps(view)
    missing_maps = filter(m -> !isfile(stitched_path(view, m)), collect(maps))
    isempty(missing_maps) && return log_line("step 2 $view: stitched maps exist, skipped")
    chunks = sort(collect(keys(TILE_PATHS[view]["aip"])))
    n = TILES_PER_COLUMN[view]
    preset = load_linc_stitch_steps()[view].tiles_per_column
    n == preset || log_line("step 2 $view: WARNING tiles_per_column $n from the project grid, preset $preset; preset steps kept")
    mkpath(joinpath(OUT_DIR, "stitched"))
    local offsets
    for m in missing_maps
        tiles = Dict(chunk => read_tile(view, m, chunk) for chunk in chunks)
        stitched, offsets = stitch_linc_tiles(tiles; view = view, system_type = SYSTEM, orientation = m == "ori",
                                              tiles_per_column = n)
        write_map(stitched_path(view, m), stitched)
    end
    open(joinpath(OUT_DIR, "stitched", "$(view)_tile_offsets.tsv"), "w") do io
        println(io, "chunk\toffset_dim1_px\toffset_dim2_px")
        for chunk in sort(collect(keys(offsets)))
            @printf(io, "%04d\t%d\t%d\n", chunk, offsets[chunk]...)
        end
    end
    map_size = size(read_map(stitched_path(view, "aip")))
    log_line("step 2 $view: $(length(chunks)) tiles stitched ($(join(missing_maps, ", "))), map $map_size")
end

# ---------------------------------------------------------------------------------------------------------------------
# Inputs of steps 3 and 4 (as PSOCTRec's batch_metrics2fibers_bids): AIP, smoothed dn, theta = -ori
# ---------------------------------------------------------------------------------------------------------------------
function fit_inputs(view)
    aip = read_map(stitched_path(view, "aip"))
    dn = Float32.(imfilter(nan_to_zero(read_map(stitched_path(view, "dn"))), Kernel.gaussian(3)))
    theta = nan_to_zero(-read_map(stitched_path(view, "ori")))
    return aip, dn, theta
end

# ---------------------------------------------------------------------------------------------------------------------
# Step 3. Register Tilted -> Normal (the registration the 3D fit does, written out for inspection)
# ---------------------------------------------------------------------------------------------------------------------
function register_tilted()
    isfile(joinpath(REG_DIR, "tilted_registered_dn.nii.gz")) && return log_line("step 3: registered maps exist, skipped")
    mkpath(REG_DIR)
    aipN, dnN, thetaN = fit_inputs("normal")
    aipT, dnT, thetaT = fit_inputs("tilted")
    linear_part = load_linc_registration_linear(; tilt_direction_deg = TILT_DIRECTION_DEG)
    prefix = joinpath(REG_DIR, "reg_tilt1")
    _, theta_reg, _, _, _, _, dn_reg = apply_psoct_registration(aipN, aipT, dnN, dnT, thetaN, thetaT, TILT_DEG, prefix, true;
                                                                system_type = SYSTEM, linear_part = linear_part)
    transform = deserialize("$(prefix)_coarse_logdn_fixedlin_tform_cache.jls")
    aip_reg = parent(warp(replace(aipT, NaN => 1e-9), transform, axes(aipN), extrapolate_value = 0.0))
    write_map(joinpath(REG_DIR, "tilted_registered_aip.nii.gz"), aip_reg)
    write_map(joinpath(REG_DIR, "tilted_registered_theta_deg.nii.gz"), rad2deg.(theta_reg))
    write_map(joinpath(REG_DIR, "tilted_registered_dn.nii.gz"), dn_reg)
    log_line("step 3: transform (fixed px -> Tilted px) linear $(transform.linear), translation $(transform.translation)")
end

function write_registration_stages()
    stages_done = all(isfile(joinpath(STAGE_DIR, "tilted_$(s)_dn.nii.gz")) for s in STAGES)
    stages_done && return log_line("step 3: registration stages exist, skipped")
    mkpath(STAGE_DIR)
    aipN, dnN, _ = fit_inputs("normal")
    aipT, dnT, _ = fit_inputs("tilted")
    final = deserialize(joinpath(REG_DIR, "reg_tilt1_coarse_logdn_fixedlin_tform_cache.jls"))
    shift_lines = readlines(joinpath(REG_DIR, "reg_tilt1_coarse_logdn_fixedlin_coarse_shift.txt"))
    t_coarse = parse.(Float64, split(only(filter(l -> startswith(l, "t_coarse"), shift_lines)))[2:3])
    transforms = Dict("0_none"   => AffineMap(Matrix{Float64}(I, 2, 2), zeros(2)),
                      "1_coarse" => AffineMap(final.linear, t_coarse),
                      "2_final"  => final)
    for s in STAGES
        dn_stage = parent(warp(max.(dnT, 1e-9), transforms[s], axes(dnN), extrapolate_value = 0.0))
        aip_stage = parent(warp(replace(aipT, NaN => 1e-9), transforms[s], axes(aipN), extrapolate_value = 0.0))
        write_map(joinpath(STAGE_DIR, "tilted_$(s)_dn.nii.gz"), dn_stage)
        write_map(joinpath(STAGE_DIR, "tilted_$(s)_aip.nii.gz"), aip_stage)
    end
    log_line("step 3: registration stages written ($(join(STAGES, ", ")))")
end

# ---------------------------------------------------------------------------------------------------------------------
# Step 4. Two-view 3D optic axis
# ---------------------------------------------------------------------------------------------------------------------
function fit_3d_axis()
    isfile(joinpath(FIT_DIR, "theta_deg.nii.gz")) && return log_line("step 4: 3D axis exists, skipped")
    mkpath(FIT_DIR)
    aipN, dnN, thetaN = fit_inputs("normal")
    aipT, dnT, thetaT = fit_inputs("tilted")
    no_mask = trues(size(dnN))
    biref3d, theta, alpha = reconstruct_fiber_orientation_3d(aipN, aipT, dnN, dnT, thetaN, thetaT, no_mask, TILT_DEG,
                                                             joinpath(FIT_DIR, "slice$(SLICE)"); system_type = SYSTEM)
    write_map(joinpath(FIT_DIR, "theta_deg.nii.gz"), rad2deg.(theta))
    write_map(joinpath(FIT_DIR, "alpha_deg.nii.gz"), rad2deg.(alpha))
    write_map(joinpath(FIT_DIR, "biref3d.nii.gz"), biref3d)
    log_line("step 4: 3D axis done, map $(size(theta))")
end

# ---------------------------------------------------------------------------------------------------------------------
# Step 5. DEC colour map of the 3D axis (no masks)
# ---------------------------------------------------------------------------------------------------------------------
function dec_map()
    cache = only(filter(f -> startswith(f, "slice$(SLICE)_data_2angles") && endswith(f, "_jl.mat"), readdir(FIT_DIR)))
    out = replace(cache, ".mat" => "_3daxis_jl.jpg")
    isfile(joinpath(FIT_DIR, out)) && return log_line("step 5: DEC map exists, skipped")
    sz = size(read_map(joinpath(FIT_DIR, "theta_deg.nii.gz")))
    RGB3DAxis(FIT_DIR, cache, trues(sz), trues(sz))
    log_line("step 5: DEC map $out")
end

# ---------------------------------------------------------------------------------------------------------------------
# Step 6. Quick-look PNGs from the saved outputs (no masks)
# ---------------------------------------------------------------------------------------------------------------------
function quick_looks()
    mkpath(QUICKLOOK_DIR)
    png(name) = joinpath(QUICKLOOK_DIR, name)
    for view in VIEWS, m in sort(collect(view_maps(view)))
        path = png("stitched_$(view)_$(m).png")
        isfile(path) && continue
        a = read_map(stitched_path(view, m))
        if m == "ori"     # hue = theta = -ori, brightness = dn
            dn = nan_to_zero(read_map(stitched_path(view, "dn")))
            value = scaled(dn, 0f0, finite_quantiles(dn, 0.99))
            save(path, white_nan.(RGB.(HSV.(mod.(-nan_to_zero(a), 180f0) .* 2f0, 1f0, value)), a))
        else
            save_gray_png(path, a)
        end
    end
    dnN = fit_inputs("normal")[2]
    logN = log10.(max.(dnN, 1f-5))
    lo, hi = finite_quantiles(logN, (0.05, 0.995))
    for s in STAGES
        path = png("registration_$(s).png")
        isfile(path) && continue
        n = scaled(logN, lo, hi)
        t = scaled(log10.(max.(read_map(joinpath(STAGE_DIR, "tilted_$(s)_dn.nii.gz")), 1f-5)), lo, hi)
        save(path, white_nan.(RGB.(n, nan_to_zero(t), n), t))
    end
    path = png("dec_decG.png")
    if !isfile(path)
        theta = deg2rad.(read_map(joinpath(FIT_DIR, "theta_deg.nii.gz")))
        alpha = deg2rad.(read_map(joinpath(FIT_DIR, "alpha_deg.nii.gz")))
        b = read_map(joinpath(FIT_DIR, "biref3d.nii.gz"))
        w = scaled(b, quantile(vec(b), 0.01), quantile(vec(b), 0.20))
        x, y, z = abs.(cos.(alpha) .* cos.(theta)), abs.(cos.(alpha) .* sin.(theta)), abs.(sin.(alpha))
        save(path, RGB.(w .* x, w .* z, w .* y))
    end
    log_line("step 6: quick looks in $QUICKLOOK_DIR")
end

# ---------------------------------------------------------------------------------------------------------------------
function main()
    mkpath(dirname(LOG_FILE))
    log_line("start: slice $SLICE, job $JOB_DIR, out $OUT_DIR, tilt $(round(TILT_DEG; digits = 2)) deg in tissue, $(Threads.nthreads()) threads")
    for view in VIEWS
        stitch_view(view)
    end
    register_tilted()
    write_registration_stages()
    fit_3d_axis()
    dec_map()
    quick_looks()
    log_line("done")
end

main()
