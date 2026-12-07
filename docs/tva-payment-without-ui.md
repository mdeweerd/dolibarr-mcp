# Enregistrer les règlements de TVA Ynamics dans Dolibarr sans l'interface web

Mission : déterminer et documenter toutes les voies possibles pour enregistrer le règlement du
solde TVA déclaré (CA3) autrement que par l'interface web (Compta > TVA > « Réglement TVA »), avec
une recommandation classée.

- Serveur : Dolibarr 24, htdocs `/var/www/extranet.ynamics.com/dolibarr24/`, URL publique
  `https://extranet.ynamics.com/dolibarr/...`, auth par en-tête `DOLAPIKEY` (utilisateur `mdeweerd`,
  droits complets).
- Aucune écriture en production n'a été faite pendant cette investigation.

## 1. Constat des capacités du serveur (sources exactes)

### 1.1 Swagger réel (340 endpoints)

`GET /api/index.php/explorer/swagger.json` (lu via le pont, `basePath: /dolibarr/api/index.php`)
renvoie **340 routes**. Vérifié : **aucune route TVA** — ni `/tva`, ni `/vatpayments`, ni
`/variouspayments`, ni `/localtaxes`.

Routes de paiement présentes sur ce serveur :

| Route | Verbes | Usage |
|---|---|---|
| `/invoices/{id}/payments` | GET, POST | règlements factures clientes |
| `/supplierinvoices/{id}/payments` | GET, POST | règlements factures fournisseurs |
| `/socialcontributions/{id}/payments` | GET, POST | règlements de cotisations (contrat analogue le plus proche) |
| `/salaries/{id}/payments` | GET, POST, PUT | paiements de salaires (champ caché `chid` obligatoire) |
| `/expensereports/{id}/payments` | GET, POST | notes de frais |

Routes bancaires présentes :

| Route | Verbes | Contrat (swagger) |
|---|---|---|
| `/bankaccounts`, `/bankaccounts/{id}` | GET/POST, GET/PUT/DELETE | comptes bancaires |
| `/bankaccounts/{id}/lines` | GET, **POST** | body requis : **date, type, label, amount** ; optionnels : category, cheque_number, cheque_writer, cheque_bank, accountancycode, datev, num_releve → renvoie l'id de ligne `llx_bank` créée |
| `/bankaccounts/{id}/lines/{line_id}/links` | GET, **POST** | body requis : **url_id, url, label, type** → écrit une ligne `llx_bank_url` |
| `/bankaccounts/lines/{line_id}` | GET | détail d'une ligne |
| `/bankaccounts/{id}/balance` | GET | solde |

Autres routes utiles : `/paiements` (GET, table `llx_paiement` uniquement), `/setup/dictionary/vat`
(GET, **taux** de TVA, pas les déclarations), `/setup/dictionary/payment_types` (GET ; valeurs constatées
sur le serveur : **VIR=2, PRE=3, CB=6, CHQ=7, LIQ=4, PAL=12, VAD=5**).

Compte bancaire concerné : `id=1`, ref `CCP` (La Banque Postale, IBAN FR45 2004 1010 1239 3344 1V03 3
7, `rappro=1`, solde constaté 354 293,30 EUR).

**Conséquence clé** : sur Dolibarr 24, l'API REST permet de créer une ligne bancaire
(`POST /bankaccounts/{id}/lines`) et un lien `llx_bank_url`, mais **aucune route ne crée de ligne
`llx_payment_vat` ni ne passe `llx_tva.paye` à 1**. Un règlement TVA « équivalent UI » n'est donc
pas atteignable en REST pur sur cette version.

### 1.2 Amont Dolibarr : PR #40767 et la route `/vatpayments`

- **PR #39088** « NEW Add REST API endpoints for financial payments » — mergée dans `develop` le
  2026-09-16. Ajoute notamment `/vatpayments` (CRUD déclarations TVA) et `POST /vatpayments/{id}/payments`.
- **PR #40767** « FIX API vatpayments: record a payment with its bank line, or not at all » — **mergée
  dans `develop` le 2026-10-13** (base `develop`, branche `fix/api-vatpayments-addpayment`). Corrections :
  transaction englobante (rollback + 400 `Payment error : …` / `Add payment to bank error : …` si
  échec), `accountid` obligatoire si le module Banque est actif (400 `accountid field missing`),
  404 `VAT declaration not found` si l'id est inconnu, `datepaye` accepte timestamp / `YYYY-MM-DD`
  (pris à midi comme le formulaire) / `YYYY-MM-DD HH:MM:SS` / RFC 3339, nouveau champ optionnel
  `closepaidvat` (défaut 1, comme le formulaire) qui passe la déclaration en `paye=1` si soldée.
- **Version** : `develop` = **Dolibarr 25.0.0-beta** (`htdocs/version.inc.php` sur `develop`). Le
  fichier `htdocs/tax/class/api_vatpayments.class.php` **n'existe pas dans la branche `24.0`**
  (404 API GitHub confirmé) → la route arrivera dans **Dolibarr 25**, pas dans une 24.x.
- **Contrat exact de `POST /vatpayments/{id}/payments` (develop, après #40767)** — lu dans
  `htdocs/tax/class/api_vatpayments.class.php` (develop) et le test hurl de la PR :
  - body JSON : `datepaye`, `amount`, `paiementtype` (**obligatoires**, `PAYMENT_FIELDS` ;
    400 « `X field missing` » sinon), `accountid` (obligatoire si module bank actif), optionnels
    `num_payment`, `note`, `closepaidvat` (défaut 1) ;
    `{id}` = `llx_tva.rowid` de la déclaration (le `chid` du formulaire est renseigné en interne
    depuis l'URL — **pas de champ caché `chid` à fournir ici**, contrairement à
    `/salaries/{id}/payments`) ;
  - succès : 200, renvoie l'id du paiement `llx_payment_vat` ; la déclaration passe `paye=1` si
    soldée ; la ligne bancaire est écrite dans la même transaction ;
  - erreurs : 400 `Bad Request: accountid field missing`, 400 `datepaye must be a timestamp or a
    date YYYY-MM-DD`, 400 `Payment error : …`, 400 `Add payment to bank error : …`, 404 `VAT
    declaration not found`.
  - routes associées (develop) : `GET /vatpayments`, `POST /vatpayments`, `GET/PUT/DELETE
    /vatpayments/{id}`, `GET /vatpayments/payments`, `GET /vatpayments/{id}/payments`,
    `GET/DELETE /vatpayments/payments/{pid}`. Droit requis : `tax` → `charges` (`lire`/`creer`).

## 2. Ce que fait l'UI Dolibarr 24 (source 24.0.4, identique famille serveur)

Formulaire `htdocs/compta/paiement_vat.php` (action de paiement d'une déclaration TVA) :
champs `chid` (id déclaration), `amounts[chid]` (montant), date (`reyear/remonth/reday`, prise à
**12:00**), `paiementtype` (id `llx_c_paiement`), `num_payment`, `note`, `accountid`, `closepaidvat`.

Écritures exactes, dans **une seule transaction** (`$db->begin()` … `commit()`/`rollback()`) :

1. `PaymentVAT::create($user, $closepaidvat)` (`htdocs/compta/tva/class/paymentvat.class.php`) :
   - `INSERT INTO llx_payment_vat (fk_tva, datec, datep, amount, fk_typepaiement, num_paiement, note, fk_user_creat, fk_bank) VALUES (chid, now, datepaye, total, paiementtype, num_payment, note, user_id, 0)`
   - si `closepaidvat` et reste à payer == 0 : `Tva::setPaid()` → `UPDATE llx_tva SET paye = 1 WHERE rowid = chid`
     (dans 24.0.4, `setPaid` ne touche que `paye` ; `llx_tva.datep/fk_typepayment/num_payment/fk_account` ne sont pas mis à jour par ce chemin).
2. `PaymentVAT::addPaymentToBank($user, 'payment_vat', '(VATPayment)', accountid, '', '')` :
   - montant signé : pour `payment_vat`, `total = -amount` ;
   - `Account::addline(datepaye, paiementtype, '(VATPayment)', -amount, num_payment, 0, $user, '', '')`
     → `INSERT INTO llx_bank (datec, dateo, datev, label, amount, amount_main_currency, fk_user_author, num_chq, fk_account, fk_type, emetteur, banque, rappro, numero_compte, num_releve, note)`
     (schéma `llx_bank` : `fk_type` = **code** du mode de paiement, ex. `PRE` ; `rappro` repris du compte ;
     `num_chq` = `num_payment` ici) ;
   - `UPDATE llx_payment_vat SET fk_bank = <bank_line_id> WHERE rowid = <payment_id>` ;
   - 2 lignes `llx_bank_url (fk_bank, url_id, url, label, type)` via `Account::add_url_line` :
     - `(bank_line_id, payment_id, '/compta/payment_vat/card.php?id=', '(paiement)', 'payment_vat')`
     - `(bank_line_id, tva_id, '/compta/tva/card.php?id=', '(<label déclaration>)', 'vat')`.

Schéma des tables (source `htdocs/install/mysql/tables/`) :

- `llx_tva` : rowid, datec, **datep** (date paiement), **datev**, **amount**, fk_typepayment, num_payment, **label**, entity, note, **paye** (0/1), fk_account, fk_user_creat, fk_user_modif.
- `llx_payment_vat` : rowid, **fk_tva**, datec, tms, **datep**, **amount**, **fk_typepaiement** (NOT NULL), num_paiement, note, **fk_bank** (NOT NULL), fk_user_creat, fk_user_modif.
- `llx_bank` : rowid, datec, datev, dateo, amount, label, fk_account, fk_user_author, fk_type (varchar(6), code), num_chq, num_releve, rappro, emetteur, banque, numero_compte, note, origin_id, origin_type, …
- `llx_bank_url` : rowid, fk_bank, url_id, url, label, type (varchar(24)).

## 3. État réel de la base — point non vérifiable depuis l'API seule

Non vérifiable ici : aucune route `/tva` ; `GET /bankaccounts/1/lines` renvoie des objets trop
volumineux pour le pont et tout `sqlfilters` testé renvoie un 500 **masqué par le pont** (message
réel lisible uniquement en curl direct, ex. `Bad Request: chid field missing`). **À valider côté
serveur** (lecture seule, sans écriture) :

```sql
SELECT rowid, datev, datep, amount, label, paye, fk_account, num_payment FROM llx_tva ORDER BY rowid DESC LIMIT 20;
SELECT p.rowid, p.fk_tva, p.datep, p.amount, p.fk_typepaiement, p.num_paiement, p.fk_bank, t.label AS decl_label
  FROM llx_payment_vat p LEFT JOIN llx_tva t ON t.rowid = p.fk_tva ORDER BY p.rowid DESC LIMIT 20;
SELECT b.rowid, b.dateo, b.datev, b.label, b.amount, b.fk_type, b.num_chq, b.rappro, b.fk_account
  FROM llx_bank b WHERE b.fk_account = 1 AND (b.label LIKE '%TVA%' OR b.label LIKE '%DGFIP%') ORDER BY b.rowid DESC;
SELECT * FROM llx_bank_url WHERE type IN ('vat','payment_vat') ORDER BY rowid DESC LIMIT 20;
```

## 4. Solutions classées (de la meilleure à la pire)

| Rang | Solution | Effort | Fiabilité | Réversibilité | Risque d'incohérence banque/compta |
|---|---|---|---|---|---|
| **1** | **b) Commande dédiée `pay_vat` dans le MCP maison** (écritures identiques à l'UI, une transaction, SQL libre interdit côté LLM) | moyen (1 commande + tests) | haute (mêmes écritures que l'UI, transaction, rollback) | haute (rollback transaction ; sinon DELETE des lignes dans l'ordre inverse, §6) | faible (une seule transaction englobante) |
| **2** | **a) Monter en Dolibarr 25** (contient `POST /vatpayments/{id}/payments`, PR #39088 + #40767 mergées dans develop = 25.0.0-beta ; **absent de la branche 24.0**) | fort (upgrade prod + fenêtre de recette) | haute (API officielle, testée upstream en hurl) | moyenne (downgrade coûteux) | faible |
| **3** | **c) Script SQL direct documenté**, exécuté manuellement | faible à l'écriture, fort en rigueur d'exécution | moyenne (dépend de l'opérateur ; pas de triggers `PAYMENTVAT_CREATE` si SQL brut) | moyenne (DELETE manuel des 4 lignes dans l'ordre inverse) | moyen (oubli d'une des 4 écritures = incohérence) |
| **4** | **d) Saisie UI manuelle** (Compta > TVA > « Réglement TVA », `paiement_vat.php`) | nul | très haute (référence) | haute (suppression du paiement via UI) | nul |

**Recommandation** : **(b) `pay_vat` maintenant**, avec migration vers l'API officielle
`POST /vatpayments/{id}/payments` dès que Dolibarr 25 stable est déployé (rang 2 devient alors le
mode par défaut). Le rang 4 reste la référence de contrôle. Le rang 3 n'est acceptable qu'en
dépannage manuel documenté.

Note REST 24 : `POST /bankaccounts/1/lines` + `POST .../links` permet de créer la ligne bancaire et
un lien `llx_bank_url` de type `vat`, mais **pas** la ligne `llx_payment_vat ni `paye=1` — ce n'est
pas équivalent à l'UI et n'est pas retenu comme solution autonome.

## 5. Contrat complet de la solution retenue : `pay_vat`

Commande MCP dédiée (le LLM ne fournit que des arguments nommés ; aucun SQL libre possible) :

| Argument | Type | Obligatoire | Description | Exemple (cas octobre 2026) |
|---|---|---|---|---|
| `declaration_id` | int | oui | `llx_tva.rowid` de la déclaration CA3 concernée (résolue par période, jamais devinée) | id de la déclaration 10/2026 |
| `amount` | nombre > 0 | oui | montant du règlement (valeur positive ; la ligne bancaire est signée négativement en interne) | `673.00` |
| `datepaye` | timestamp entier ou `YYYY-MM-DD` | oui | date du prélèvement (jour seul pris à 12:00 comme l'UI) | `2026-11-26` |
| `payment_type_id` | int | oui | id `llx_c_paiement` (VIR=2, **PRE=3**, CB=6 sur ce serveur) | `3` |
| `accountid` | int | oui | compte bancaire (`1` = CCP) | `1` |
| `num_payment` | string | non | référence du règlement (champ `num_chq` de la ligne bancaire) | `TVA1-112026-3310CA3` |
| `note` | string | non | note du paiement | `Règlement TVA 10/2026 (CA3)` |
| `closepaidvat` | 0/1 | non, défaut 1 | passe la déclaration en `paye=1` si soldée (défaut = comportement UI) | `1` |
| `executing_user_id` | int | oui | utilisateur Dolibarr exécutant (`fk_user_creat` / `fk_user_author`) | id de `mdeweerd` |

Ordre d'exécution (une transaction ; rollback si une étape échoue, messages d'erreur relayés
tels quels) :

1. Vérifier que la déclaration `llx_tva.rowid = declaration_id` existe (sinon 404 `VAT declaration not found`).
2. `INSERT INTO llx_payment_vat (fk_tva, datec, datep, amount, fk_typepaiement, num_paiement, note, fk_user_creat, fk_bank) VALUES (…)` → `payment_id`.
3. Si `closepaidvat=1` et `reste à payer == 0` : `UPDATE llx_tva SET paye=1 WHERE rowid=declaration_id`.
4. `INSERT INTO llx_bank (datec, dateo, datev, label, amount, fk_user_author, num_chq, fk_account, fk_type, rappro, …) VALUES (…)` avec `amount = -amount`, `label='(VATPayment)'`, `fk_type` = code du mode (`PRE`), `num_chq = num_payment` → `bank_line_id`.
5. `UPDATE llx_payment_vat SET fk_bank = bank_line_id WHERE rowid = payment_id`.
6. `INSERT INTO llx_bank_url` × 2 : `(bank_line_id, payment_id, '/compta/payment_vat/card.php?id=', '(paiement)', 'payment_vat')` et `(bank_line_id, declaration_id, '/compta/tva/card.php?id=', '(<label>)', 'vat')`.
7. `COMMIT`. Réponse : `{payment_id, bank_line_id}`. En cas d'échec : `ROLLBACK` + message brut.

Variante d'implémentation retenue (**API uniquement**, décision du 2026-12-07) : le pont expose
`pay_vat` qui appelle `POST /vatpayments/{declaration_id}/payments` — endpoint Dolibarr ≥ 25
(PR #39088 + #40767) exécutant exactement les écritures ci-dessus dans une transaction, avec les
triggers. Aucun SQL libre côté LLM, aucun wrapper PHP/SSH/DB. Sur le serveur 24 actuel, la route
n'existant pas, l'outil renvoie le 404 de Dolibarr relayé tel quel (corrigé dans le pont) ; le
premier règlement réel (TVA 10/2026) passera donc après le passage en Dolibarr 25.

## 6. Plan de vérification sans polluer la production

1. **Aucun test en production pendant l'investigation** (respecté).
2. **Premier cas réel = TVA d'octobre 2026** (673,00 EUR, prélèvement DGFIP 26/11/2026, réf
   `TVA1-112026-3310CA3`, compte 1/CCP, PRE=3) : c'est l'écriture qui reste à saisir et qui sert de
   validation de bout en bout. La TVA de novembre 2026 (1 030,40 EUR, mi-décembre) suivra le même
   chemin éprouvé.
3. **Dry-run** : exécuter `pay_vat` dans une transaction explicitement annulée (`ROLLBACK`) ou
   sur une copie de la base, puis contrôler par les SELECT de lecture du §3 que rien n'est écrit.
4. **Vérifications après écriture réelle** (lecture seule) : `llx_payment_vat` (1 ligne, `fk_bank`
   renseigné), `llx_tva.paye=1`, `llx_bank` (1 ligne négative, `fk_type='PRE'`, `num_chq` = référence),
   `llx_bank_url` (2 lignes), solde du compte 1 diminué de 673,00.
5. **Rollback exact** (si besoin) : dans une transaction, dans l'ordre inverse :
   `DELETE FROM llx_bank_url WHERE fk_bank = <bank_line_id>;` → `DELETE FROM llx_bank WHERE rowid = <bank_line_id>;` →
   `DELETE FROM llx_payment_vat WHERE rowid = <payment_id>;` → `UPDATE llx_tva SET paye = 0 WHERE rowid = <declaration_id>;` puis COMMIT.
6. **Côté pont** : tant que la correction du pont n'est pas déployée, tout test d'API se fait en
   curl direct pour lire le message d'erreur brut de Dolibarr (ex. `Bad Request: chid field
   missing`), le pont masquant actuellement les 400.

## 7. Points non vérifiables / hypothèses

- L'existence et l'id `llx_tva.rowid` de la déclaration CA3 d'octobre 2026 : non lisible via l'API
  24 (pas de route TVA) — à relever avec le SELECT du §3.
- Le contenu exact des erreurs 500 masquées du pont sur `/bankaccounts/1/lines` avec `sqlfilters` :
  non lisible sans curl direct.
- La présence d'un éventuel backport de `/vatpayments` sur la branche 24.0 : écartée (fichier absent
  de `refs/heads/24.0` au 2026-12-07) ; à re-vérifier lors de la sortie de chaque 24.0.x.
