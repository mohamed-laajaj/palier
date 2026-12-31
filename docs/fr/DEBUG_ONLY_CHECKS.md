# Contrôles absents en mode optimisé

[English · inventaire de référence](../DEBUG_ONLY_CHECKS.md) · [Accueil](README.md)

Python retire les `assert` avec `-O`. Rust retire les `debug_assert!`, `debug_assert_eq!` et `debug_assert_ne!` lors de la compilation en mode release. Aucun contrôle de validité, de sécurité ou d’isolation des sessions ne doit en dépendre. Une entrée non valide ou une réponse de cache incorrecte doit provoquer une erreur **même en mode optimisé**.

Le contrôle automatique vérifie le code de production. Il compare le fichier, le symbole et le nombre d’assertions à [l’inventaire unique](../DEBUG_ONLY_CHECKS.md). Pour chaque ajout, déplacement ou suppression, actualisez cet inventaire et justifiez le pire cas.

| Classe | Quand l’utiliser |
|---|---|
| A | L’opération suivante échoue immédiatement et sans résultat incorrect. |
| B | Un contrôle inconditionnel en amont garantit déjà l’invariant. |
| C | Seules les mesures ou les performances sont en jeu. |
| D | Une régression de performance mesurée justifie l’exception. Citez la mesure. |

Depuis la racine du dépôt :

```sh
python tools/check_debug_only.py --list
python tools/check_debug_only.py --check
python tools/check_debug_only.py --cases
```

Le contrôle ne développe pas les macros Rust personnalisées. Il ne recense pas les branches Python `if __debug__:` qui ne contiennent pas d’assertion. La revue de code reste nécessaire.
