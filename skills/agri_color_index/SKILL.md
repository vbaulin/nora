---
name: agri_color_index
exec_type: python
command: run.py
input_format: stdin
output_format: json
timeout: 30
requires_hardware: true
parameters:
  - name: image_path
    type: string
    default: /tmp/capture.jpg
---
# Ripeness & Color Analysis
Calculates color histograms and mean HSL values to track grape ripening.

### Logic
Processes `/tmp/capture.jpg` for green and purple image fractions. The current
`ripeness_estimate` is a color ratio, not measured sugar or Brix. Illumination,
cultivar and camera settings can change it without a physiological change.
Use repeated comparable images for color trends; a sugar or harvest claim
requires independent field-matched measurements and validation.

### Outputs
Returns a JSON object with `mean_hue`, `mean_saturation`, `saturation_index`
(equal to `mean_saturation`, kept for compatibility), and `ripeness_estimate`.

### Input validation
Input must be a JSON object; malformed or non-object JSON is rejected with a
JSON error and nonzero exit. `image_path` must be a non-empty ASCII absolute
path string (booleans/numbers are rejected), confined to configured media roots
or the legacy capture files, with traversal and symlink escapes rejected, and
must name an existing regular image file.
