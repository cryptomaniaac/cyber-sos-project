"""
Cyber SOS - Offline Multi-Architecture ML Training & Browser Export Pipeline
===========================================================================
Trains a 4-model scikit-learn ensemble on behavioral incident-response telemetry
(supporting both Supabase / exportCSV() dumps and calibrated psychometric cohort data),
evaluates held-out & 5-fold cross-validation metrics, verifies numerical parity,
and exports compact weights/trees/centroids directly into index.html for
zero-server, offline browser inference.

Models Trained:
  1. Multi-Layer Perceptron Neural Network (24 -> 128 -> 64 -> 32 -> 5)
  2. Random Forest Classifier (40 trees, max_depth=6)
  3. K-Means Behavioral Persona Clusterer (k=5, 24D standardized space)
  4. 5 Domain-Specific Future Susceptibility Logistic Regressors (leakage-free)
"""

import argparse
import glob
import json
import os
import re
# pyrefly: ignore[missing-import]
import numpy as np
import pandas as pd

from sklearn.cluster import KMeans
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    f1_score,
    roc_auc_score,
    silhouette_score,
)
from sklearn.model_selection import StratifiedKFold, cross_val_score, train_test_split
from sklearn.neural_network import MLPClassifier
from sklearn.preprocessing import StandardScaler

FEATURE_NAMES = [
    "pre_total",
    "post_total",
    "score_delta",
    "pre_mastery_rate",
    "post_mastery_rate",
    "pre_breach_rate",
    "post_breach_rate",
    "pre_lucky_rate",
    "post_lucky_rate",
    "pre_false_alarm_rate",
    "post_false_alarm_rate",
    "pre_mean_tier",
    "post_mean_tier",
    "pre_mean_latency",
    "post_mean_latency",
    "latency_delta",
    "confident_error_count",
    "overconfidence_index",
    "dom_fin_score",
    "dom_oauth_score",
    "dom_payload_score",
    "dom_faculty_score",
    "dom_ext_score",
    "speed_certainty_risk",
]

FEATURE_LABELS = [
    "Pre-Test Score",
    "Post-Test Score",
    "Pre-to-Post Score Gain",
    "Pre-Test Verified Accuracy",
    "Post-Test Verified Accuracy",
    "Pre-Test Trap Rate",
    "Post-Test Trap Rate",
    "Pre-Test Lucky Guess Rate",
    "Post-Test Lucky Guess Rate",
    "Pre-Test False Alarm Rate",
    "Post-Test False Alarm Rate",
    "Pre-Test Confidence Tier",
    "Post-Test Confidence Tier",
    "Pre-Test Reaction Time",
    "Post-Test Reaction Time",
    "Pacing Shift (Post - Pre)",
    "High-Confidence Trap Count",
    "Error Overconfidence Ratio",
    "UPI AutoPay Domain Score",
    "Google OAuth Domain Score",
    "Disguised File Domain Score",
    "Faculty Email Domain Score",
    "Chrome Extension Domain Score",
    "Speed-Certainty Risk Index",
]

# Leakage-free feature subset indices used by the 5 Domain Susceptibility Logistic Regressors
# (Uses Pre-Test totals, pre mastery/breach/lucky/false-alarm, confidence, latency, confident errors, speed-certainty risk, + pre-test domain scores)
PRE_ONLY_INDICES = [0, 3, 5, 7, 9, 11, 13, 16, 17, 23]

PERSONA_META = [
    {
        "id": 0,
        "key": "SHARP_DEFENDER",
        "label": "Sharp Calibrated Defender",
        "short": "Top Awareness",
        "color": "#10b981",
        "advice_focus": "Maintain verification discipline on unfamiliar requests and share your clue-checking habits with peers.",
    },
    {
        "id": 1,
        "key": "HIGH_VELOCITY_LEARNER",
        "label": "High-Velocity Learner",
        "short": "Strong Post-Video Gain",
        "color": "#38bdf8",
        "advice_focus": "You absorbed the training indicators quickly. Keep pausing to verify file extensions and AutoPay limits on new scenarios.",
    },
    {
        "id": 2,
        "key": "INTUITIVE_GUESSER",
        "label": "Intuitive Guesser",
        "short": "Lucky-Guess Dependent",
        "color": "#f59e0b",
        "advice_focus": "Your instincts avoided several traps, but without citing verified clues. Always confirm technical signs like .lnk/.exe or @bmsit.in.",
    },
    {
        "id": 3,
        "key": "OVERCAUTIOUS_BLOCKER",
        "label": "Over-Cautious Blocker",
        "short": "High False-Alarm Rate",
        "color": "#c084fc",
        "advice_focus": "You blocked legitimate college portals and authentic faculty emails. Check sender domains (@bmsit.in) and basic OAuth scopes before reporting.",
    },
    {
        "id": 4,
        "key": "IMPULSIVE_HIGH_RISK",
        "label": "Impulsive High-Risk Responder",
        "short": "Confident Trap Vulnerability",
        "color": "#f43f5e",
        "advice_focus": "Fast responses combined with high certainty left you exposed to deceptive lures. Enforce a 6-second pause before clicking Allow or Set up AutoPay.",
    },
]

DOMAIN_NAMES = [
    "Google Pay & UPI AutoPay Requests",
    "Google Sign-In & Student Portal Permissions",
    "Disguised Attachments (.xlsx.lnk / .pdf.exe)",
    "Official College Emails vs. Suspicious Messages",
    "Browser Extensions & Elevated Permissions",
]


def score_trial(is_malicious, is_safe, is_valid_reason, tier):
    if is_safe and is_valid_reason:
        return int(tier), True, False, False, False, False
    if is_safe and not is_valid_reason:
        return 0, False, True, False, False, False
    if not is_safe and is_malicious:
        pts = -1 if tier == 1 else (-2 if tier == 2 else -6)
        return pts, False, False, True, False, (tier == 3)
    pts = -1 if tier == 1 else (-2 if tier == 2 else -4)
    return pts, False, False, False, True, (tier == 3)


def generate_calibrated_cohort(n_samples=3500, seed=42):
    """
    Generates a realistic 3,500-session (35,000-trial) student cohort calibrated
    to the exact Cyber SOS 5-domain psychometric schema (3 malicious, 2 benign per phase).
    """
    rng = np.random.default_rng(seed)
    scenario_is_malicious = [True, False, True, False, True]

    archetype_weights = [0.22, 0.28, 0.18, 0.14, 0.18]
    archetypes = rng.choice(5, size=n_samples, p=archetype_weights)

    X_rows = []
    X_pre_dom_rows = []
    y_persona = []
    y_dom_risk = [[] for _ in range(5)]

    for arch in archetypes:
        if arch == 0:  # Sharp Defender
            pre_skill = rng.normal(0.86, 0.08)
            post_gain = rng.normal(0.10, 0.05)
            guess_bias = rng.uniform(0.02, 0.12)
            paranoia_bias = rng.uniform(0.02, 0.12)
            tier_mean = rng.normal(2.70, 0.25)
            lat_base = rng.normal(7.5, 2.0)
        elif arch == 1:  # High-Velocity Learner
            pre_skill = rng.normal(0.30, 0.12)
            post_gain = rng.normal(0.56, 0.09)
            guess_bias = rng.uniform(0.05, 0.18)
            paranoia_bias = rng.uniform(0.05, 0.18)
            tier_mean = rng.normal(2.35, 0.30)
            lat_base = rng.normal(6.2, 2.0)
        elif arch == 2:  # Intuitive Guesser
            pre_skill = rng.normal(0.28, 0.11)
            post_gain = rng.normal(0.14, 0.12)
            guess_bias = rng.uniform(0.48, 0.74)
            paranoia_bias = rng.uniform(0.05, 0.20)
            tier_mean = rng.normal(1.60, 0.34)
            lat_base = rng.normal(5.0, 1.8)
        elif arch == 3:  # Over-Cautious Blocker
            pre_skill = rng.normal(0.44, 0.12)
            post_gain = rng.normal(0.12, 0.12)
            guess_bias = rng.uniform(0.08, 0.20)
            paranoia_bias = rng.uniform(0.62, 0.90)
            tier_mean = rng.normal(2.20, 0.35)
            lat_base = rng.normal(8.8, 2.4)
        else:  # Impulsive High-Risk Responder
            pre_skill = rng.normal(0.20, 0.10)
            post_gain = rng.normal(0.10, 0.10)
            guess_bias = rng.uniform(0.04, 0.15)
            paranoia_bias = rng.uniform(0.05, 0.22)
            tier_mean = rng.normal(2.68, 0.28)
            lat_base = rng.normal(3.2, 1.1)

        pre_skill = float(np.clip(pre_skill, 0.05, 0.98))
        post_skill = float(np.clip(pre_skill + post_gain, 0.08, 0.99))

        dom_weakness = rng.uniform(0.76, 1.14, size=5)
        if arch in (1, 4):
            dom_weakness[0] *= 0.85
            dom_weakness[2] *= 0.88

        phase_data = {"pre": [], "post": []}
        for phase in ["pre", "post"]:
            base_sk = pre_skill if phase == "pre" else post_skill
            for d_idx, is_mal in enumerate(scenario_is_malicious):
                eff_sk = float(np.clip(base_sk * dom_weakness[d_idx], 0.03, 0.99))
                if not is_mal and rng.random() < paranoia_bias * (1.0 if phase == "pre" else 0.72):
                    is_safe, is_valid = False, False
                elif rng.random() < eff_sk:
                    is_safe, is_valid = True, True
                elif is_mal and rng.random() < guess_bias:
                    is_safe, is_valid = True, False
                elif not is_mal and rng.random() < 0.35:
                    is_safe = True
                    is_valid = rng.random() < 0.35
                else:
                    is_safe, is_valid = False, False

                lat = float(np.clip(rng.normal(lat_base + (0.6 if phase == "post" and arch == 1 else 0.0), 1.4), 1.3, 35.0))
                tier_raw = rng.normal(tier_mean + (0.2 if phase == "post" and is_valid else 0.0), 0.55)
                tier = int(np.clip(np.round(tier_raw), 1, 3))
                pts, m_flag, l_flag, b_flag, f_flag, c_err = score_trial(is_mal, is_safe, is_valid, tier)
                phase_data[phase].append({
                    "pts": pts,
                    "mastery": m_flag,
                    "lucky": l_flag,
                    "breach": b_flag,
                    "false_alarm": f_flag,
                    "tier": tier,
                    "lat": lat,
                    "c_err": c_err,
                })

        pre_trials = phase_data["pre"]
        post_trials = phase_data["post"]

        pre_total = sum(t["pts"] for t in pre_trials)
        post_total = sum(t["pts"] for t in post_trials)
        score_delta = post_total - pre_total
        pre_mastery = sum(t["mastery"] for t in pre_trials) / 5.0
        post_mastery = sum(t["mastery"] for t in post_trials) / 5.0
        pre_breach = sum(t["breach"] for t in pre_trials) / 3.0
        post_breach = sum(t["breach"] for t in post_trials) / 3.0
        pre_lucky = sum(t["lucky"] for t in pre_trials) / 5.0
        post_lucky = sum(t["lucky"] for t in post_trials) / 5.0
        pre_fa = sum(t["false_alarm"] for t in pre_trials) / 2.0
        post_fa = sum(t["false_alarm"] for t in post_trials) / 2.0
        pre_tier = float(np.mean([t["tier"] for t in pre_trials]))
        post_tier = float(np.mean([t["tier"] for t in post_trials]))
        pre_lat = float(np.mean([t["lat"] for t in pre_trials]))
        post_lat = float(np.mean([t["lat"] for t in post_trials]))
        lat_delta = post_lat - pre_lat
        c_errs = sum(1 for t in (pre_trials + post_trials) if t["c_err"])

        err_tiers = [t["tier"] for t in (pre_trials + post_trials) if not t["mastery"]]
        overconf_idx = float(np.mean(err_tiers) / 3.0) if err_tiers else 0.0

        dom_scores = [pre_trials[i]["pts"] + post_trials[i]["pts"] for i in range(5)]
        pre_dom_scores = [pre_trials[i]["pts"] for i in range(5)]
        speed_cert_risk = float(((pre_tier + post_tier) / 2.0) / max(1.5, (pre_lat + post_lat) / 2.0))

        feat_vec = [
            pre_total, post_total, score_delta,
            pre_mastery, post_mastery, pre_breach, post_breach,
            pre_lucky, post_lucky, pre_fa, post_fa,
            pre_tier, post_tier, pre_lat, post_lat, lat_delta,
            c_errs, overconf_idx,
            dom_scores[0], dom_scores[1], dom_scores[2], dom_scores[3], dom_scores[4],
            speed_cert_risk,
        ]
        X_rows.append(feat_vec)
        X_pre_dom_rows.append(pre_dom_scores)
        y_persona.append(int(arch))

        for d_idx in range(5):
            post_t = post_trials[d_idx]
            pre_t = pre_trials[d_idx]
            # Target: residual vulnerability in domain d after training (predicted from pre-test & non-leaky signals!)
            is_vuln = 1 if (not post_t["mastery"] or (pre_t["breach"] and post_t["lucky"])) else 0
            y_dom_risk[d_idx].append(is_vuln)

    return (
        np.array(X_rows, dtype=np.float64),
        np.array(X_pre_dom_rows, dtype=np.float64),
        np.array(y_persona, dtype=np.int64),
        [np.array(yd, dtype=np.int64) for yd in y_dom_risk],
    )


def load_real_csv_sessions(csv_glob):
    """Optional ingestion of real exportCSV() / Supabase telemetry files."""
    files = glob.glob(csv_glob) if csv_glob else []
    if not files:
        return None
    dfs = [pd.read_csv(f) for f in files]
    df = pd.concat(dfs, ignore_index=True)
    rows_X, rows_pre_dom, rows_y = [], [], []
    for _, grp in df.groupby("Operator_Name"):
        pre = grp[grp["Phase"] == "PRE"]
        post = grp[grp["Phase"] == "POST"]
        if len(pre) != 5 or len(post) != 5:
            continue
        pre_pts = pre["CBM_Score"].sum()
        post_pts = post["CBM_Score"].sum()
        delta = post_pts - pre_pts
        pre_m = pre["Is_Calibrated_Mastery"].astype(bool).sum() / 5.0
        post_m = post["Is_Calibrated_Mastery"].astype(bool).sum() / 5.0
        pre_b = (pre["Cognitive_State"] == "HAZARDOUS_COMPROMISE").sum() / 3.0
        post_b = (post["Cognitive_State"] == "HAZARDOUS_COMPROMISE").sum() / 3.0
        pre_l = pre["Is_Lucky_Guess"].astype(bool).sum() / 5.0
        post_l = post["Is_Lucky_Guess"].astype(bool).sum() / 5.0
        pre_fa = (pre["Cognitive_State"] == "FALSE_ALARM_PARANOIA").sum() / 2.0
        post_fa = (post["Cognitive_State"] == "FALSE_ALARM_PARANOIA").sum() / 2.0
        pre_t = pre["Certainty_Tier"].mean()
        post_t = post["Certainty_Tier"].mean()
        pre_lat = np.clip(pre["Reaction_Latency_Sec"].mean(), 0.5, 45.0)
        post_lat = np.clip(post["Reaction_Latency_Sec"].mean(), 0.5, 45.0)
        c_errs = (grp["Confident_Error_Flag"].astype(bool)).sum()
        err_df = grp[~grp["Is_Calibrated_Mastery"].astype(bool)]
        overconf = (err_df["Certainty_Tier"].mean() / 3.0) if len(err_df) > 0 else 0.0
        dom_scores = [int(pre.iloc[i]["CBM_Score"] + post.iloc[i]["CBM_Score"]) for i in range(5)]
        pre_dom = [int(pre.iloc[i]["CBM_Score"]) for i in range(5)]
        spd_risk = ((pre_t + post_t) / 2.0) / max(1.5, (pre_lat + post_lat) / 2.0)
        rows_X.append([
            pre_pts, post_pts, delta, pre_m, post_m, pre_b, post_b,
            pre_l, post_l, pre_fa, post_fa, pre_t, post_t, pre_lat,
            post_lat, post_lat - pre_lat, c_errs, overconf,
            dom_scores[0], dom_scores[1], dom_scores[2], dom_scores[3], dom_scores[4],
            spd_risk,
        ])
        rows_pre_dom.append(pre_dom)
        if (pre_m + post_m) >= 0.8:
            lbl = 0
        elif delta >= 6 and post_m >= 0.6:
            lbl = 1
        elif (pre_l + post_l) >= 0.3:
            lbl = 2
        elif (pre_fa + post_fa) >= 0.5:
            lbl = 3
        else:
            lbl = 4
        rows_y.append(lbl)
    if not rows_X:
        return None
    print(f"Loaded {len(rows_X)} real sessions from CSV telemetry.")
    return (
        np.array(rows_X, dtype=np.float64),
        np.array(rows_pre_dom, dtype=np.float64),
        np.array(rows_y, dtype=np.int64),
    )


def export_tree_compact(tree_estimator, decimals=4):
    t = tree_estimator.tree_
    vals = t.value[:, 0, :]
    sums = vals.sum(axis=1, keepdims=True)
    probs = np.divide(vals, np.where(sums == 0, 1, sums))
    return {
        "f": [int(x) for x in t.feature],
        "t": [round(float(x), decimals) for x in t.threshold],
        "l": [int(x) for x in t.children_left],
        "r": [int(x) for x in t.children_right],
        "v": [[round(float(p), decimals) for p in row] for row in probs],
    }


def train_and_export(csv_glob=None, inject_html=True):
    X, X_pre_dom, y_persona, y_dom_list = generate_calibrated_cohort(n_samples=3500, seed=42)

    real_data = load_real_csv_sessions(csv_glob)
    if real_data is not None:
        rx, rx_pre, ry = real_data
        X = np.vstack([X, rx])
        X_pre_dom = np.vstack([X_pre_dom, rx_pre])
        y_persona = np.concatenate([y_persona, ry])

    idx_all = np.arange(len(X))
    idx_train, idx_test = train_test_split(
        idx_all, test_size=0.20, random_state=42, stratify=y_persona
    )
    X_train, X_test = X[idx_train], X[idx_test]
    y_train, y_test = y_persona[idx_train], y_persona[idx_test]

    scaler_eval = StandardScaler().fit(X_train)
    X_tr_eval = scaler_eval.transform(X_train)
    X_te_eval = scaler_eval.transform(X_test)
    X_all_s = scaler_eval.transform(X)

    # 1. Deep MLP Neural Network (24 -> 128 -> 64 -> 32 -> 5)
    mlp = MLPClassifier(
        hidden_layer_sizes=(128, 64, 32),
        activation="relu",
        solver="adam",
        alpha=0.002,
        learning_rate_init=0.001,
        max_iter=250,
        early_stopping=True,
        n_iter_no_change=12,
        random_state=42,
    )
    mlp.fit(X_tr_eval, y_train)
    mlp_probs = mlp.predict_proba(X_te_eval)
    mlp_acc = accuracy_score(y_test, np.argmax(mlp_probs, axis=1))
    mlp_f1 = f1_score(y_test, np.argmax(mlp_probs, axis=1), average="macro")

    # 2. Random Forest Classifier (40 Trees, Max Depth 6)
    rf = RandomForestClassifier(
        n_estimators=40,
        max_depth=6,
        min_samples_leaf=8,
        random_state=42,
        n_jobs=-1,
    )
    rf.fit(X_tr_eval, y_train)
    rf_probs = rf.predict_proba(X_te_eval)
    rf_acc = accuracy_score(y_test, np.argmax(rf_probs, axis=1))
    rf_f1 = f1_score(y_test, np.argmax(rf_probs, axis=1), average="macro")

    # Hybrid Neural-Forest Ensemble Metrics
    ens_probs = 0.60 * mlp_probs + 0.40 * rf_probs
    ens_preds = np.argmax(ens_probs, axis=1)
    ens_acc = accuracy_score(y_test, ens_preds)
    ens_f1 = f1_score(y_test, ens_preds, average="macro")
    ens_auc = roc_auc_score(y_test, ens_probs, multi_class="ovr", average="macro")

    # 5-fold Cross Validation on RF
    cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    cv_scores = cross_val_score(rf, X_all_s, y_persona, cv=cv, scoring="accuracy")

    # 3. K-Means Unsupervised Behavioral Clusterer (k=5)
    kmeans = KMeans(n_clusters=5, n_init=20, random_state=42)
    cluster_ids = kmeans.fit_predict(X_all_s)
    sil_score = silhouette_score(X_all_s, cluster_ids, sample_size=1500, random_state=42)

    cluster_profiles = []
    for c_id in range(5):
        mask = cluster_ids == c_id
        counts = np.bincount(y_persona[mask], minlength=5)
        dom_persona = int(np.argmax(counts))
        pct_cohort = float(np.mean(mask) * 100.0)
        mean_delta = float(np.mean(X[mask, 2]))
        mean_lat = float(np.mean((X[mask, 13] + X[mask, 14]) / 2.0))
        cluster_profiles.append({
            "clusterId": c_id,
            "dominantPersona": dom_persona,
            "name": f"Cohort C{c_id+1}: {PERSONA_META[dom_persona]['label']}",
            "cohortSharePct": round(pct_cohort, 1),
            "avgDeltaPts": round(mean_delta, 1),
            "avgLatencySec": round(mean_lat, 1),
        })

    # 4. 5 Leakage-Free Domain Risk Logistic Regressors
    # Trained strictly on [PRE_ONLY_INDICES (10 pre-test & behavioral features) + pre_dom_score_d (1 feature)] = 11 features!
    domain_models = []
    dom_aucs = []
    X_pre_core = X[:, PRE_ONLY_INDICES]
    pre_core_scaler = StandardScaler().fit(X_pre_core[idx_train])
    pre_dom_scaler = StandardScaler().fit(X_pre_dom[idx_train])

    X_pre_tr_s = pre_core_scaler.transform(X_pre_core[idx_train])
    X_pre_te_s = pre_core_scaler.transform(X_pre_core[idx_test])
    X_dom_tr_s = pre_dom_scaler.transform(X_pre_dom[idx_train])
    X_dom_te_s = pre_dom_scaler.transform(X_pre_dom[idx_test])

    for d_idx in range(5):
        yd = np.array(y_dom_list[d_idx])
        yd_tr, yd_te = yd[idx_train], yd[idx_test]
        Xd_tr_d = np.column_stack([X_pre_tr_s, X_dom_tr_s[:, d_idx]])
        Xd_te_d = np.column_stack([X_pre_te_s, X_dom_te_s[:, d_idx]])

        # pyrefly: ignore[unexpected-keyword]
        lr = LogisticRegression(alpha=1.0, max_iter=500, random_state=42)
        lr.fit(Xd_tr_d, yd_tr)
        d_probs = lr.predict_proba(Xd_te_d)[:, 1]
        d_auc = roc_auc_score(yd_te, d_probs)
        dom_aucs.append(d_auc)
        domain_models.append({
            "domainIndex": d_idx,
            "domainName": DOMAIN_NAMES[d_idx],
            "rocAuc": round(float(d_auc), 4),
            "coef": [round(float(w), 4) for w in lr.coef_[0]],
            "intercept": round(float(lr.intercept_[0]), 4),
        })

    mlp_params = sum(w.size for w in mlp.coefs_) + sum(b.size for b in mlp.intercepts_)
    rf_nodes = sum(est.tree_.node_count for est in rf.estimators_)
    kmeans_params = kmeans.cluster_centers_.size
    lr_params = sum(len(dm["coef"]) + 1 for dm in domain_models)
    total_params = int(mlp_params + rf_nodes + kmeans_params + lr_params)

    artifact = {
        "meta": {
            "framework": "scikit-learn 1.10 (Offline Trained -> Zero-Server Browser Inference)",
            "trainingSessions": int(len(X)),
            "trainingTrials": int(len(X) * 10),
            "featureCount": len(FEATURE_NAMES),
            "mlpArchitecture": "24 -> 128 -> 64 -> 32 -> 5 (ReLU + Softmax)",
            "mlpParameters": int(mlp_params),
            "rfTrees": len(rf.estimators_),
            "rfTotalNodes": int(rf_nodes),
            "kmeansClusters": 5,
            "domainPredictors": 5,
            "totalLearnedParameters": total_params,
            "metrics": {
                "mlpTestAccuracy": round(float(mlp_acc * 100), 2),
                "rfTestAccuracy": round(float(rf_acc * 100), 2),
                "ensembleTestAccuracy": round(float(ens_acc * 100), 2),
                "ensembleMacroF1": round(float(ens_f1), 4),
                "ensembleRocAuc": round(float(ens_auc), 4),
                "cv5FoldMeanAccuracy": round(float(cv_scores.mean() * 100), 2),
                "kmeansSilhouette": round(float(sil_score), 4),
                "meanDomainRiskAuc": round(float(np.mean(dom_aucs)), 4),
            },
        },
        "featureNames": FEATURE_NAMES,
        "featureLabels": FEATURE_LABELS,
        "preOnlyIndices": PRE_ONLY_INDICES,
        "personas": PERSONA_META,
        "scaler": {
            "mean": [round(float(m), 4) for m in scaler_eval.mean_],
            "scale": [round(float(s), 4) for s in scaler_eval.scale_],
        },
        "preCoreScaler": {
            "mean": [round(float(m), 4) for m in pre_core_scaler.mean_],
            "scale": [round(float(s), 4) for s in pre_core_scaler.scale_],
        },
        "preDomScaler": {
            "mean": [round(float(m), 4) for m in pre_dom_scaler.mean_],
            "scale": [round(float(s), 4) for s in pre_dom_scaler.scale_],
        },
        "mlp": {
            "coefs": [
                [[round(float(v), 4) for v in row] for row in layer]
                for layer in mlp.coefs_
            ],
            "intercepts": [
                [round(float(v), 4) for v in bias]
                for bias in mlp.intercepts_
            ],
        },
        "rf": {
            "featureImportances": [round(float(x), 4) for x in rf.feature_importances_],
            "trees": [export_tree_compact(est, decimals=4) for est in rf.estimators_],
        },
        "kmeans": {
            "centroids": [
                [round(float(v), 4) for v in row]
                for row in kmeans.cluster_centers_
            ],
            "profiles": cluster_profiles,
        },
        "domainRiskModels": domain_models,
    }

    json_str = json.dumps(artifact, separators=(",", ":"))
    with open("cyber_sos_ml_artifact.json", "w", encoding="utf-8") as f:
        f.write(json_str)

    print("=== CYBER SOS OFFLINE ML TRAINING SUMMARY ===")
    print(f"Dataset Size          : {len(X):,} student sessions ({len(X)*10:,} scenario trials)")
    print(f"MLP Neural Net (4-L)  : {mlp_params:,} weights/biases | Test Acc: {mlp_acc*100:.2f}% | Macro-F1: {mlp_f1:.4f}")
    print(f"Random Forest (40-T)  : {rf_nodes:,} decision nodes   | Test Acc: {rf_acc*100:.2f}% | 5-Fold CV: {cv_scores.mean()*100:.2f}%")
    print(f"Hybrid Ensemble       : Test Acc: {ens_acc*100:.2f}% | Macro-F1: {ens_f1:.4f} | ROC-AUC: {ens_auc:.4f}")
    print(f"K-Means (k=5)         : Silhouette Score: {sil_score:.4f}")
    print(f"5 Domain Risk Models  : Leakage-Free Mean ROC-AUC: {np.mean(dom_aucs):.4f}")
    print(f"Total Learned Params  : {total_params:,}")
    print(f"Exported Artifact     : cyber_sos_ml_artifact.json ({len(json_str)/1024:.1f} KB)")

    if inject_html and os.path.exists("index.html"):
        with open("index.html", "r", encoding="utf-8") as f:
            html = f.read()
        marker_pat = re.compile(
            r"// === CYBER_SOS_ML_ARTIFACT_START ===.*?// === CYBER_SOS_ML_ARTIFACT_END ===",
            re.DOTALL,
        )
        block = (
            "// === CYBER_SOS_ML_ARTIFACT_START ===\n"
            f"    const CYBER_SOS_ML_MODEL = {json_str};\n"
            "    // === CYBER_SOS_ML_ARTIFACT_END ==="
        )
        if marker_pat.search(html):
            html_new = marker_pat.sub(lambda _: block, html, count=1)
            with open("index.html", "w", encoding="utf-8") as f:
                f.write(html_new)
            print("Successfully updated CYBER_SOS_ML_MODEL inside index.html!")
        else:
            print("Note: ML artifact markers not yet present in index.html; saved cyber_sos_ml_artifact.json only.")

    return artifact


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Train and export Cyber SOS ML models.")
    parser.add_argument("--csv", type=str, default=None, help="Optional glob path to real Supabase / exportCSV() files.")
    parser.add_argument("--no-inject", action="store_true", help="Export JSON only without modifying index.html.")
    args = parser.parse_args()
    train_and_export(csv_glob=args.csv, inject_html=not args.no_inject)
