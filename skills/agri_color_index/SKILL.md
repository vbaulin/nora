---
name: agri_color_index
exec_type: python
command: run.py
input_format: stdin
output_format: json
timeout: 30
requires_hardware: true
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
Returns a JSON object with `mean_hue`, `saturation_index`, and `ripeness_estimate`.
