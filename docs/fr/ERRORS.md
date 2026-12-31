# Erreurs d’une application

[English](../ERRORS.md) · [Accueil](README.md)

Le message d’une exception peut contenir le nom d’un client, une requête ou un chemin de fichier. Palier ne l’envoie jamais au navigateur. Le reste de la page continue de fonctionner.

| Ce qui échoue | Ce que lit le visiteur |
|---|---|
| Le script, une vue, une formule, une lecture ou un bloc de chat | « Ce contenu n’a pas pu être chargé. » |
| Une commande | « La commande a échoué. » |
| Une commande arrêtée par une `TimeoutError` ou une `ConnectionError` | « Issue indéterminée. » L’écriture a pu aboutir : vérifiez avant de recommencer. |
| Une réponse du chat | La réponse est signalée en échec. |

Chaque message se termine par une référence que le visiteur peut vous transmettre, par exemple `Référence : E-1A65032E`. La section [Trouver la cause](#trouver-la-cause) indique où la chercher.

`query.error` contient ce même texte fixe et la référence : vous pouvez l’afficher. Quelques refus viennent de Palier, par exemple quand une commande lit une requête qui n’est pas prête. Ils gardent leur propre texte, qui ne contient jamais de valeur, et n’ont pas de référence.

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

Cherchez la référence dans la sortie de `palier run` :

```text
palier: E-1A65032E ValueError at app.py:7 in charger, called at app.py:14 in lignes
```

La référence désigne un endroit de votre code, pas un visiteur ni un instant. Deux visiteurs qui citent la même ont rencontré la même erreur. Elle ne change pas au redémarrage, mais change si vous déplacez les lignes concernées.

Une erreur affichée par plusieurs éléments est écrite et comptée une seule fois. Si elle se reproduit, sa ligne n’est réécrite qu’après une minute, avec le nombre de répétitions. Chaque worker applique cette limite de son côté.

Pour une alerte, surveillez le compteur de `/metrics` : `app_errors` en JSON, `palier_app_errors_total` au format Prometheus. Il compte toutes les erreurs depuis le démarrage du serveur, y compris les répétitions qui ne sont pas écrites. Une exception interceptée par votre code, une lecture remplacée par de nouveaux paramètres ou une demande annulée ne sont pas des erreurs.

Si le worker échoue à lire une page de tableau distant, le tableau affiche la référence du journal à côté du bouton de réessai. En cas de coupure réseau ou d’échec de téléchargement, le navigateur peut ne pas recevoir de référence.

### Ce que contient le journal

Une ligne contient des types d’exception, des noms de fichiers relatifs au dossier d’import, des numéros de ligne et des noms de fonctions. Elle ne contient ni message, ni valeur, ni chemin absolu. Les noms de fichiers et de fonctions décrivent tout de même votre application : protégez le journal comme le code source. Palier ne filtre pas ce que votre code affiche ou journalise lui-même.

### Voir la trace complète

Lancez `palier run --inspect app.py`. La trace de chaque erreur s’affiche dans votre terminal, pas dans la page. Elle peut contenir des données : n’utilisez pas `--inspect` pour un service dont la sortie est collectée.

`palier export html` s’arrête si une formule, une lecture ou le script échoue. La cause s’affiche dans le terminal et aucun rapport n’est écrit. Un rapport qui affiche `query.error` est bien écrit, et la ligne de sa référence s’affiche dans le terminal.
