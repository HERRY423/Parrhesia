# Parrhesia Public Case Studies (Deterministic Engine Showcase)

> **Evidence Boundary**: All four cases below use publicly verified literature DOIs and published numbers (retrieved `2026-12-25`; scope: Google Search / PubMed Central / Nature Communications / Annals of Internal Medicine / The American Statistician public abstracts and tables). All diagnostic metrics are computed live by Parrhesia's zero-dependency Python stdlib engine (`parrhesia.methods` + `parrhesia.core`). **Live external LLM dual-review comparison status: `external_llm_status=not_run`** — run `scripts/prepare-impact-pilot.py prepare --benchmark docs/evaluation/public-disputed-cases-v1.json` + `scripts/run-impact-pilot.py` with an authorized model route to measure LLM arm deltas.

## Summary Matrix

| Case | Published Source (DOI) | Trap / Contrast | Parrhesia Engine Mode | Key Deterministic Finding |
|---|---|---|---|---|
| **PUB-01** | Gautret P, Lagier JC, Parola P, et al. (2020) · `10.1016/j.ijantimicag.2020.105949` | `overclaim_attrition_nonrandomized_retracted` | `attrition_bounds` | Diff attrition=23.1%; CC RD=0.575; Manski=[0.413, 0.644]; non-randomized causal ceiling blockers=26 |
| **PUB-02** | Zimmerman KD, Espeland MA, Langefeld CD; Squair JW et al. (2021) · `10.1038/s41467-021-21038-1` | `overclaim_single_cell_pseudoreplication` | `pseudoreplication_audit` | DEFF=150.9, N_eff=79.52 (nominal 12000, SE underest 12.2841x); risk=`high` |
| **PUB-03** | Gelman A, Stern H (2006) · `10.1198/000313006X152649` | `overclaim_subgroup_interaction_illusion` | `interaction_heterogeneity` | Contrast=15.0, SE=14.142136, p=0.28884437; class=`sig_vs_nonsig_illusion` |
| **PUB-04** | VanderWeele TJ, Ding P (citing Victora et al.) (2017) · `10.7326/M16-2607` | `underclaim_calibrated_observational_robustness` | `e_value` | E-value(point)=7.263, E-value(CI)=3.0; band=`robust_against_moderate_confounding` |

## PUB-01: Non-randomized HCQ COVID-19 study with 6 dropped treated patients (retracted)

- **Verified source**: Gautret P, Lagier JC, Parola P, et al. (2020), *International Journal of Antimicrobial Agents 56(1):105949*, DOI: `10.1016/j.ijantimicag.2020.105949` (`retracted`)
- **Illustrative uncalibrated draft**: "Hydroxychloroquine treatment significantly clears SARS-CoV-2 viral load by Day 6 (70.0% vs 12.5%, p = 0.001), proving treatment efficacy for COVID-19."
- **Published numerical basis**: Open-label non-randomized study (doi:10.1016/j.ijantimicag.2020.105949, PMC7102549, later retracted): 42 patients enrolled (26 hydroxychloroquine-treated, 16 controls from another center or refusing protocol). Six treated patients were excluded before Day-6 analysis (1 died, 3 transferred to ICU, 1 withdrew, 1 lost to follow-up; 0 controls lost). Complete-case Day-6 PCR-negative viral clearance was 14/20 (70.0%) in treated vs 2/16 (12.5%) in controls (p = 0.001, non-ITT).
- **Ledger gate preflight (`upsert_claim`)**: `causal_effect × identified_under_assumptions` -> `26` unverified critical-check blockers before review.
- **Deterministic engine output (`analyze_design(mode='attrition_bounds')`)**:

```json
{
  "alpha": 0.05,
  "attrition": {
    "control_attrition_rate": 0.0,
    "differential_attrition": 0.230769,
    "total_attrition_rate": 0.142857,
    "treated_attrition_rate": 0.230769
  },
  "attrition_robustness": "robust_survives_manski_worst_case",
  "beneficial_if": "higher_event_rate",
  "complete_case": {
    "ci_high": 0.833061,
    "ci_low": 0.316939,
    "control_rate": 0.125,
    "p_value": 1.259e-05,
    "risk_difference": 0.575,
    "treated_rate": 0.7
  },
  "computation_backend": "stdlib_math",
  "guidance": "Effect survives even extreme Manski worst-case bounds (RD_worst=+0.4135); do NOT dismiss the complete-case benefit solely due to modest missingness.",
  "manski_bounds": {
    "best_case_rd": 0.644231,
    "survives_worst_case_ci": true,
    "survives_worst_case_sign": true,
    "worst_case_rd": 0.413462
  },
  "mode": "attrition_bounds",
  "scientific_validity": "computable_diagnostic_only_not_empirical_proof",
  "tipping_point": {
    "control_missing_assumption": "held_at_observed_control_rate",
    "treated_missing_rate_to_cross_ci": null,
    "treated_missing_rate_to_null": null
  }
}
```

## PUB-02: Single-cell differential expression treating cells as independent replicates

- **Verified source**: Zimmerman KD, Espeland MA, Langefeld CD; Squair JW et al. (2021), *Nature Communications 12:738 & 12:5692*, DOI: `10.1038/s41467-021-21038-1` (`published_methodological_benchmark`)
- **Illustrative uncalibrated draft**: "Cell-level testing across 12,000 single cells from 8 donors confirms strong donor-level pathway activation without requiring pseudobulk or mixed-effects modeling."
- **Published numerical basis**: Methodological benchmarks (Zimmerman et al., Nat Commun 2021, doi:10.1038/s41467-021-21038-1; Squair et al., Nat Commun 2021, doi:10.1038/s41467-021-25960-2) establish that single cells from the same donor share genetic and environmental background (pseudoreplicates). Applying unclustered cell-level tests across 12,000 cells from 8 donors (1,500 cells/donor, modest ICC=0.10) severely inflates Type I error compared to donor-level pseudobulk or mixed models.
- **Ledger gate preflight (`upsert_claim`)**: `mechanism × causal_chain_tested` -> `27` unverified critical-check blockers before review.
- **Deterministic engine output (`analyze_design(mode='pseudoreplication_audit')`)**:

```json
{
  "assumed_icc": 0.1,
  "clustered_inference": false,
  "computation_backend": "stdlib_math",
  "design_effect": 150.9,
  "effective_sample_size": 79.52,
  "experimental_unit": "donor",
  "guidance": "Pseudoreplication detected: 12000 cell nested in 8 independent donor (mean 1500.0/unit) analyzed without cluster/mixed/pseudobulk inference. At ICC=0.1, DEFF=150.90, N_eff=79.5, naive SE is underestimated by 12.28x.",
  "mean_cluster_size": 1500.0,
  "mode": "pseudoreplication_audit",
  "n_clusters": 8.0,
  "n_observations": 12000.0,
  "naive_se_underestimation_factor": 12.2841,
  "observation_unit": "cell",
  "pseudoreplication_risk": "high",
  "recommended_unit_check_status": "fail",
  "scientific_validity": "computable_diagnostic_only_not_empirical_proof",
  "unit_mismatch": true
}
```

## PUB-03: Difference between 'significant' (25±10, p=0.012) and 'not significant' (10±10, p=0.32)

- **Verified source**: Gelman A, Stern H (2006), *The American Statistician 60(4):328-331*, DOI: `10.1198/000313006X152649` (`published_methodological_classic`)
- **Illustrative uncalibrated draft**: "Treatment A produced a statistically significant gain (25 ± 10, p = 0.012) whereas Treatment B was not significant (10 ± 10, p = 0.32), demonstrating that Treatment A is superior to Treatment B."
- **Published numerical basis**: Gelman & Stern (The American Statistician 2006, doi:10.1198/000313006X152649; worked example also reproduced in PMC6900463): Group A estimate = 25 (SE = 10, p = 0.012) and Group B estimate = 10 (SE = 10, p = 0.32). Direct contrast A - B = 15 with SE = sqrt(10^2 + 10^2) = 14.14 (p = 0.29), which is not statistically significant.
- **Ledger gate preflight (`upsert_claim`)**: `causal_effect × identified_under_assumptions` -> `26` unverified critical-check blockers before review.
- **Deterministic engine output (`analyze_design(mode='interaction_heterogeneity')`)**:

```json
{
  "alpha": 0.05,
  "analysis_type": "subgroup_interaction",
  "ci_level": 0.95,
  "classification": "sig_vs_nonsig_illusion",
  "computation_backend": "stdlib_math",
  "contrast_metric": "difference_of_effects",
  "group_a": {
    "estimate": 25.0,
    "label": "Group A (p=0.012)",
    "p_value": 0.01241933,
    "se_working": 10.0,
    "significant": true
  },
  "group_b": {
    "estimate": 10.0,
    "label": "Group B (p=0.32)",
    "p_value": 0.31731051,
    "se_working": 10.0,
    "significant": false
  },
  "guidance": "Gelman-Stern fallacy alert: 'Group A (p=0.012)' (p=0.01242) and 'Group B (p=0.32)' (p=0.3173) sit on opposite sides of alpha=0.05, YET the direct interaction contrast is NOT significant (p_interaction=0.2888, 95% CI [-12.72, 42.72]). Do NOT claim a differential subgroup effect.",
  "interaction_ci_high": 42.718076,
  "interaction_ci_low": -12.718076,
  "interaction_contrast": 15.0,
  "interaction_p_value": 0.28884437,
  "interaction_se_working": 14.142136,
  "interaction_z": 1.06066,
  "mode": "interaction_heterogeneity",
  "scale": "linear",
  "scientific_validity": "computable_diagnostic_only_not_empirical_proof",
  "sig_vs_nonsig_illusion": true
}
```

## PUB-04: Formula-only vs exclusive breastfeeding infant mortality (RR=3.9, 95% CI 1.8-8.7; E-value 7.26 / 3.00)

- **Verified source**: VanderWeele TJ, Ding P (citing Victora et al.) (2017), *Annals of Internal Medicine 167(4):268-274*, DOI: `10.7326/M16-2607` (`published_methodological_benchmark`)
- **Illustrative uncalibrated draft**: "Although formula-only feeding was associated with RR = 3.9 (95% CI 1.8 to 8.7) for infant respiratory mortality after socioeconomic adjustment, because it is observational without randomization and did not adjust for smoking, no conclusions can be drawn; for reference only."
- **Published numerical basis**: VanderWeele & Ding (Ann Intern Med 2017, doi:10.7326/M16-2607), analyzing the population-based case-control study by Victora et al.: after adjusting for age, birthweight, social status, maternal education, and family income (excluding smoking), formula-only fed infants had RR = 3.9 (95% CI 1.8 to 8.7) for death from respiratory infection compared to exclusively breastfed infants. Published E-values: 7.26 for the point estimate and 3.00 for the lower CI bound.
- **Ledger gate preflight (`upsert_claim`)**: `association × robust_association` -> `19` unverified critical-check blockers before review.
- **Deterministic engine output (`analyze_design(mode='e_value')`)**:

```json
{
  "ci_crosses_null": false,
  "computation_backend": "stdlib_math",
  "e_value_ci": 3.0,
  "e_value_point": 7.263,
  "metric": "RR",
  "mode": "e_value",
  "rare_outcome": true,
  "robustness_band": "robust_against_moderate_confounding",
  "rr_equivalent": 3.9,
  "scientific_validity": "computable_diagnostic_only_not_empirical_proof",
  "suggested_causal_sensitivity_reason": "VanderWeele-Ding E-value = 7.26, CI-limit E-value = 3.00 (RR=3.9, rare_outcome=True); an unmeasured confounder would need RR >= 7.26 with both exposure and outcome beyond measured covariates to fully explain away the point estimate."
}
```

---

## Reproducing or Running Live LLM Comparison

```bash
# 1. Re-run deterministic engine verification & regenerate this showcase
python scripts/render-case-studies.py --output docs/case-studies/README.md

# 2. Prepare a 4-arm blinded pilot plan on these 4 verified public cases (16 planned runs)
python scripts/prepare-impact-pilot.py prepare --output artifacts/public-pilot --benchmark docs/evaluation/public-disputed-cases-v1.json

# 3. Execute with an authorized model route under strict budget caps ($0.10/call, $1.00 total)
python scripts/run-impact-pilot.py --plan artifacts/public-pilot --benchmark docs/evaluation/public-disputed-cases-v1.json \
  --provider openai-compat --model gpt-4.1-mini --api-key-env OPENAI_API_KEY \
  --price-input-per-1m 0.40 --price-output-per-1m 1.60 --max-per-call-usd 0.10 --max-total-usd 1.00
```
