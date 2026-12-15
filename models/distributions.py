"""Distribuciones estadisticas por tipo de prop (v4.0.0).

Familias probabilisticas implementadas:
- **Beta-Binomial + Poisson/NB de volumen** (`beta_binomial_threes_over_under`)
  para triples (`player_threes`) cuando hay volumen de `3PA` y acierto historico:
  separa volumen de intentos (estable) de eficiencia 3P% (fuertemente
  regresionada via prior Beta).
- **Gamma-Poisson Predictiva (Bayesiana conjugada)** (`gamma_poisson_over_under`)
  para conteos discretos (`player_rebounds`, `player_assists`, `player_threes`),
  incorporando la incertidumbre de parametro sin inestabilidad de metodo de
  momentos en muestras pequenas.
- **Normal truncada en 0 calibrada por momento exacto** (`truncated_normal_over_under`)
  para `player_points` y respaldo, con correccion de continuidad en lineas enteras.
- **CDF empirica con desplazamiento aditivo acotado en 0** (`empirical_over_under`)
  para combinadas (`PRA`, `PR`, `PA`, `RA`), preservando varianza y correlacion.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Sequence, Tuple

import numpy as np
from scipy import optimize, stats

DISCRETE_STATS = {
    "player_threes",
    "player_assists",
    "player_rebounds",
    "player_points",
    "player_pra",
    "player_pr",
    "player_pa",
    "player_ra",
}

COMBINED_STATS = {"player_pra", "player_pr", "player_pa", "player_ra"}


def _safe_mean_std(mean: float, std: float) -> Tuple[float, float]:
    mean = max(0.0, float(mean or 0.0))
    std = max(1e-6, float(std or 0.0))
    std = min(std, max(1.0, mean * 2.5))
    return mean, std


def _finish(p_over: float, p_under: float, p_push: float, family: str) -> Dict[str, Any]:
    p_over = max(0.0, min(1.0, float(p_over)))
    p_under = max(0.0, min(1.0, float(p_under)))
    p_push = max(0.0, min(1.0, float(p_push)))
    denom = p_over + p_under
    if denom <= 1e-12:
        return {
            "p_over": 0.5,
            "p_under": 0.5,
            "p_push": p_push,
            "p_over_uncond": 0.5 * (1.0 - p_push),
            "p_under_uncond": 0.5 * (1.0 - p_push),
            "family": family,
        }
    p_over = p_over / denom
    p_under = p_under / denom
    p_over = max(0.03, min(0.97, p_over))
    p_under = max(0.03, min(0.97, p_under))
    total = p_over + p_under
    p_over_c = p_over / total
    p_under_c = p_under / total
    no_push = max(0.0, 1.0 - p_push)
    return {
        "p_over": p_over_c,
        "p_under": p_under_c,
        "p_push": p_push,
        "p_over_uncond": p_over_c * no_push,
        "p_under_uncond": p_under_c * no_push,
        "family": family,
    }


def _truncnorm_loc_for_mean(target_mean: float, sigma: float) -> float:
    """Resuelve ``mu`` tal que ``E[X | X >= 0] == target_mean`` con escala ``sigma``."""
    if target_mean <= 1e-6:
        return -10.0 * sigma
    if target_mean / sigma >= 3.5:
        return target_mean

    def _residual(mu: float) -> float:
        alpha = -mu / sigma
        if alpha > 30.0:
            return (-sigma * sigma / mu) - target_mean
        sf = float(stats.norm.sf(alpha))
        if sf <= 1e-300:
            return (-sigma * sigma / mu) - target_mean
        mills = float(stats.norm.pdf(alpha)) / sf
        return (mu + sigma * mills) - target_mean

    hi = target_mean
    lo = min(-sigma, target_mean - 4.0 * sigma)
    for _ in range(40):
        if _residual(lo) <= 0.0:
            break
        lo *= 2.0
    try:
        return float(optimize.brentq(_residual, lo, hi, xtol=1e-6, maxiter=60))
    except ValueError:
        return target_mean


def poisson_over_under(mean: float, line: float) -> Dict[str, Any]:
    mean = max(1e-6, float(mean or 0.0))
    threshold = math.floor(float(line))
    p_over = float(stats.poisson.sf(threshold, mean))
    if float(line).is_integer():
        p_under = float(stats.poisson.cdf(threshold - 1, mean))
        p_push = float(stats.poisson.pmf(threshold, mean))
    else:
        p_under = float(stats.poisson.cdf(threshold, mean))
        p_push = 0.0
    return _finish(p_over, p_under, p_push, "poisson")


def negative_binomial_params(mean: float, variance: float) -> Optional[Tuple[float, float]]:
    """Metodo de momentos para NB. Devuelve (r, p) o None si no aplica."""
    mean = float(mean or 0.0)
    variance = float(variance or 0.0)
    if mean <= 0:
        return None
    if variance <= mean * 1.02:
        return None
    r = (mean * mean) / max(1e-9, variance - mean)
    if not math.isfinite(r) or r <= 0:
        return None
    r = min(r, 1_000_000.0)
    p = r / (r + mean)
    return r, p


def negative_binomial_over_under(mean: float, variance: float, line: float) -> Dict[str, Any]:
    params = negative_binomial_params(mean, variance)
    if params is None:
        return poisson_over_under(mean, line)
    r, p = params
    threshold = math.floor(float(line))
    p_over = float(stats.nbinom.sf(threshold, r, p))
    if float(line).is_integer():
        p_under = float(stats.nbinom.cdf(threshold - 1, r, p))
        p_push = float(stats.nbinom.pmf(threshold, r, p))
    else:
        p_under = float(stats.nbinom.cdf(threshold, r, p))
        p_push = 0.0
    return _finish(p_over, p_under, p_push, "negative_binomial")


def gamma_poisson_over_under(
    mean: float,
    variance: float,
    line: float,
    *,
    n_obs: float = 15.0,
) -> Dict[str, Any]:
    """Predictiva Bayesiana conjugada Gamma-Poisson (Binomial Negativa estable).

    Incorpora la incertidumbre en la tasa ``lambda`` proporcional a ``1 / n_obs``
    (``var_pred = var_obs + mean^2 / (n_obs + 5)``), evitando saltos bruscos
    entre Poisson y NB cuando ``variance ~ mean`` en muestras cortas.
    """
    mean = max(1e-6, float(mean or 0.0))
    n_eff = max(3.0, float(n_obs or 10.0))
    # Calibracion v4.1: correccion posterior ligera (0.15x) para evitar
    # sobre-asimetria y sesgo bajista en conteos bajos (ej. asistencias).
    param_var = (mean * mean) / (n_eff + 10.0)
    var_pred = max(mean * 1.02, float(variance or mean) + 0.15 * param_var)
    params = negative_binomial_params(mean, var_pred)
    if params is None:
        return poisson_over_under(mean, line)
    r, p = params
    threshold = math.floor(float(line))
    p_over = float(stats.nbinom.sf(threshold, r, p))
    if float(line).is_integer():
        p_under = float(stats.nbinom.cdf(threshold - 1, r, p))
        p_push = float(stats.nbinom.pmf(threshold, r, p))
    else:
        p_under = float(stats.nbinom.cdf(threshold, r, p))
        p_push = 0.0
    return _finish(p_over, p_under, p_push, "gamma_poisson")


def beta_binomial_threes_over_under(
    expected_3pa: float,
    made_3p: float,
    att_3p: float,
    line: float,
    *,
    prior_pct: float = 0.36,
    prior_strength: float = 100.0,
    var_3pa: Optional[float] = None,
) -> Dict[str, Any]:
    """Modelo jerarquico para triples: ``N ~ NB/Poisson(3PA)``, ``X | N ~ BetaBin(N, a, b)``.

    Separa volumen de intentos (``expected_3pa``) de acierto ``3P%`` regresionado
    con prior Beta(36, 64), eliminando falsos positivos por rachas de tiro.
    """
    lam_3pa = max(0.1, float(expected_3pa or 0.0))
    alpha = max(1.0, float(prior_pct) * float(prior_strength) + max(0.0, float(made_3p)))
    beta = max(1.0, (1.0 - float(prior_pct)) * float(prior_strength) + max(0.0, float(att_3p) - float(made_3p)))
    p_mean = alpha / (alpha + beta)

    # Mezcla exacta sobre distribucion discreta de intentos N = 0..n_max
    n_max = min(35, max(18, int(math.ceil(lam_3pa + 5.0 * math.sqrt(max(lam_3pa, var_3pa or lam_3pa))))))
    ns = np.arange(0, n_max + 1)
    nb_params = negative_binomial_params(lam_3pa, float(var_3pa)) if var_3pa else None
    if nb_params is not None:
        r_att, p_att = nb_params
        pmf_n = stats.nbinom.pmf(ns, r_att, p_att)
    else:
        pmf_n = stats.poisson.pmf(ns, lam_3pa)
    pmf_n = pmf_n / max(1e-12, float(pmf_n.sum()))

    threshold = math.floor(float(line))
    is_int = float(line).is_integer()
    p_over = 0.0
    p_under = 0.0
    p_push = 0.0
    for n_val, w_n in zip(ns, pmf_n):
        if w_n < 1e-7:
            continue
        n_int = int(n_val)
        if n_int == 0:
            if threshold < 0:
                p_over += float(w_n)
            elif is_int and threshold == 0:
                p_push += float(w_n)
            else:
                p_under += float(w_n)
            continue
        p_over += float(w_n) * float(stats.betabinom.sf(threshold, n_int, alpha, beta))
        if is_int:
            p_under += float(w_n) * float(stats.betabinom.cdf(threshold - 1, n_int, alpha, beta))
            p_push += float(w_n) * float(stats.betabinom.pmf(threshold, n_int, alpha, beta))
        else:
            p_under += float(w_n) * float(stats.betabinom.cdf(threshold, n_int, alpha, beta))

    res = _finish(p_over, p_under, p_push, "beta_binomial_3pt")
    res["shrunk_3p_pct"] = round(p_mean * 100.0, 2)
    return res


def truncated_normal_over_under(mean: float, std: float, line: float) -> Dict[str, Any]:
    mean, std = _safe_mean_std(mean, std)
    mu = _truncnorm_loc_for_mean(mean, std)
    a = (0.0 - mu) / std
    dist = stats.truncnorm(a=a, b=np.inf, loc=mu, scale=std)
    if float(line).is_integer() and line > 0:
        p_over = float(dist.sf(line + 0.5))
        p_under = float(dist.cdf(line - 0.5))
        p_push = max(0.0, float(dist.cdf(line + 0.5) - dist.cdf(line - 0.5)))
    else:
        p_over = float(dist.sf(line))
        p_under = float(dist.cdf(line))
        p_push = 0.0
    return _finish(p_over, p_under, p_push, "truncated_normal")


def empirical_over_under(samples: Sequence[float], line: float) -> Dict[str, Any]:
    arr = np.asarray([float(x) for x in samples if x is not None and math.isfinite(float(x))], dtype=float)
    if arr.size < 3:
        return {
            "p_over": 0.5,
            "p_under": 0.5,
            "p_push": 0.0,
            "p_over_uncond": 0.5,
            "p_under_uncond": 0.5,
            "family": "empirical_insufficient",
        }
    is_push = np.isclose(arr, line, atol=1e-6, rtol=0.0) if float(line).is_integer() else np.zeros(arr.size, dtype=bool)
    p_push = float(np.mean(is_push))
    over_count = float(np.sum((arr > line) & (~is_push)))
    under_count = float(np.sum((arr < line) & (~is_push)))
    n_non_push = over_count + under_count
    p_over = (over_count + 1.0) / (n_non_push + 2.0)
    p_under = (under_count + 1.0) / (n_non_push + 2.0)
    return _finish(p_over, p_under, p_push, "empirical")


def _shift_empirical_samples(arr: np.ndarray, projection: float) -> np.ndarray:
    """Compatibility helper: discrete counts must stay on the integer lattice."""
    return np.maximum(0.0, np.rint(arr))


def _projected_empirical(arr: np.ndarray, projection: float, line: float) -> Dict[str, Any]:
    """Tilt integer outcomes toward the target mean, preserving legal support.

    A scalar shift creates impossible fractional counts and pushes at half-lines.
    Exponential tilting changes weights only; targets outside observed support
    are bounded by that support and the normal component supplies tail support.
    """
    counts = np.maximum(0.0, np.rint(arr))
    centered = counts - float(counts.mean())
    scale = max(1.0, float(np.std(counts)))
    z = centered / scale
    target = max(float(counts.min()), min(float(counts.max()), float(projection)))
    def weights(theta):
        logits = theta * z
        out = np.exp(logits - np.max(logits))
        return out / out.sum()
    if float(np.ptp(counts)) < 1e-9:
        w = np.full(counts.size, 1.0 / counts.size)
    else:
        lo, hi = -60.0, 60.0
        for _ in range(45):
            mid = (lo + hi) / 2.0
            if float(np.dot(counts, weights(mid))) < target:
                lo = mid
            else:
                hi = mid
        w = weights((lo + hi) / 2.0)
    push = np.isclose(counts, line, atol=1e-6, rtol=0) if float(line).is_integer() else np.zeros(counts.size, dtype=bool)
    p_push = float(w[push].sum())
    # Retain the historical Laplace smoothing on non-push observations.
    n = float(counts.size)
    over = (n * float(w[(counts > line) & ~push].sum()) + 1.0) / (n * (1.0 - p_push) + 2.0)
    return _finish(over * (1.0 - p_push), (1.0 - over) * (1.0 - p_push), p_push, "empirical")


def over_under_probability(
    stat_key: str,
    projection: float,
    std: float,
    line: float,
    *,
    samples: Optional[Sequence[float]] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Elige la distribucion estadistica segun mercado y evidencia disponible."""
    if extra and extra.get("ensemble_weights"):
        from models.model_lab import ensemble_distribution
        return ensemble_distribution(stat_key,projection,std,line,samples,extra)
    if stat_key in COMBINED_STATS and samples is not None and len(samples) > 0:
        arr = np.asarray(
            [float(x) for x in samples if x is not None and math.isfinite(float(x))],
            dtype=float,
        )
        if arr.size >= 3:
            emp = _projected_empirical(arr, max(0.0, float(projection)), line)
            if extra and extra.get("stabilize_combined"):
                # Calibracion v4.1 para PRA/P+R/P+A/R+A: mezcla suave entre CDF
                # empirica y Normal truncada para eliminar saltos discretos en n<15.
                tn = truncated_normal_over_under(projection, std, line)
                w_emp = min(0.55, float(arr.size) / 30.0)
                p_over = w_emp * emp["p_over_uncond"] + (1.0 - w_emp) * tn["p_over_uncond"]
                p_under = w_emp * emp["p_under_uncond"] + (1.0 - w_emp) * tn["p_under_uncond"]
                p_push = w_emp * emp["p_push"] + (1.0 - w_emp) * tn["p_push"]
                return _finish(p_over, p_under, p_push, "empirical_hybrid")
            return emp

    if stat_key == "player_threes":
        # Si tenemos volumen de 3PA + acierto historico, usar Beta-Binomial jerarquica
        if extra and float(extra.get("expected_3pa") or 0.0) > 0.2 and float(extra.get("att_3p") or 0.0) >= 5.0:
            return beta_binomial_threes_over_under(
                # Preserve the supplied mean after role/matchup adjustments and direct-rate blending.
                expected_3pa=max(0.1, float(projection) / max(1e-6,
                    (36.0 + float(extra.get("made_3p") or 0)) / (100.0 + float(extra["att_3p"])))),

                made_3p=float(extra.get("made_3p") or 0.0),
                att_3p=float(extra["att_3p"]),
                line=line,
                var_3pa=extra.get("var_3pa"),
            )
        variance = max(float(projection), float(std) ** 2)
        if extra and extra.get("use_bayesian_gp"):
            return gamma_poisson_over_under(projection, variance, line, n_obs=float(extra.get("n_obs") or 15.0))
        return negative_binomial_over_under(projection, variance, line)

    if stat_key in ("player_assists", "player_rebounds"):
        variance = max(float(projection), float(std) ** 2)
        if extra and extra.get("use_bayesian_gp"):
            return gamma_poisson_over_under(projection, variance, line, n_obs=float(extra.get("n_obs") or 15.0))
        return negative_binomial_over_under(projection, variance, line)

    if stat_key in COMBINED_STATS:
        return truncated_normal_over_under(projection, std, line)

    return truncated_normal_over_under(projection, std, line)


def sample_projection(
    projection: float,
    std: float,
    n_eff: float,
    rng: np.random.Generator,
) -> float:
    n_eff = max(1.0, float(n_eff or 1.0))
    se = max(0.05, float(std or 1.0) / math.sqrt(n_eff))
    return max(0.0, float(rng.normal(projection, se)))


def sample_projection_and_std(
    projection: float,
    std: float,
    n_eff: float,
    rng: np.random.Generator,
) -> Tuple[float, float]:
    n_eff = max(2.0, float(n_eff or 2.0))
    base_std = max(0.1, float(std or 1.0))
    df = max(2.0, n_eff - 1.0)
    chi2 = float(rng.chisquare(df))
    std_b = base_std * math.sqrt(df / max(1e-6, chi2))
    std_b = max(base_std * 0.55, min(base_std * 1.85, std_b))
    se_mean = max(0.05, std_b / math.sqrt(n_eff))
    proj_b = max(0.0, float(rng.normal(projection, se_mean)))
    return proj_b, std_b


def probability_for_projection(
    stat_key: str,
    projection: float,
    std: float,
    line: float,
    *,
    samples: Optional[Sequence[float]] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return over_under_probability(stat_key, projection, std, line, samples=samples, extra=extra)
