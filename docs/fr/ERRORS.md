# Erreurs d’une application

[English](../ERRORS.md) · [Accueil](README.md)

Le message d’une exception peut contenir le nom d’un client, une requête ou un chemin de fichier. Palier ne l’envoie jamais au navigateur. Le reste de la page continue de fonctionner.

| Ce qui échoue | Ce que lit le visiteur |
|---|---|
| Le script, une vue, une formule, une lecture ou un bloc de chat | « Ce contenu n’a pas pu être chargé. » |
| Une commande | « La commande a échoué. » |
| Une commande arrêtée par une `TimeoutError` ou une `ConnectionError` | « Issue indéterminée. » L’écriture a pu aboutir : vérifiez avant de recommencer. |
| Une réponse du chat | La réponse est signalée en échec. |

`query.error` contient ce même texte fixe : vous pouvez l’afficher. Quelques refus viennent de Palier, par exemple quand une commande lit une requête qui n’est pas prête. Ils gardent leur propre texte, qui ne contient jamais de valeur.

## Expliquer un refus au visiteur

Une exception s’adresse à vous. Si le visiteur peut agir, renvoyez le refus depuis la commande et affichez le résultat :

```python
import palier as p

stock = p.state(1)

@p.command
def commander():
    if not stock():
        return "error", "Épuisé. Choisissez un autre article."
    stock.set(stock() - 1)
    return "success", "Commande acceptée."

p.button("Commander", command=commander)

@p.view
def issue():
    if resultat := commander.result():
        ton, message = resultat
        p.callout(message, tone=ton)
```

Un refus renvoyé termine normalement la commande. Les états modifiés sont conservés et les lectures citées dans `invalidates=` sont relancées : vérifiez avant d’écrire. Dans l’[exemple de réservation](../../examples/reactive/reservations.py), une contrainte SQLite départage les demandes et la commande transforme ce conflit en message.

Une formule qui intercepte l’échec d’une lecture asynchrone reçoit aussi le texte fixe. L’exception d’origine est dans `__cause__`. Servez-vous de son type pour choisir un message, sans afficher son texte.

## Trouver la cause

Lancez `palier run --inspect app.py`. La trace complète s’affiche dans votre terminal, pas dans la page. Elle peut contenir des données : n’utilisez pas `--inspect` pour un service dont la sortie est collectée.

`palier export html` s’arrête si une formule, une lecture ou le script échoue. La cause s’affiche dans le terminal et aucun rapport n’est écrit.
