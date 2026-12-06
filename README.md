# Storage — le stockage des médias de Bobi.Studio

*[English version](README.en.md)*

L'infrastructure de stockage des médias : volumes des nœuds, disques, serveurs réseau et accès par projet. Service de [bobi.studio](https://github.com/bob-integration/bobistudio), monté sur `services/storage/`, réglé dans Réglages → Stockage.

## Ce que ça fait

Le service porte l'infrastructure, pas le travail sur les médias : celui-ci est dans la base des médias et dans `media_manager`.

## Volumes des nœuds

Le volume média de chaque nœud, avec son occupation et son état.

## Disques

Les disques locaux de chaque nœud : formater (GPT, une partition ext4), monter de façon persistante sans bloquer le démarrage si le disque manque, démonter, régler la mise en veille. Chaque volume reçoit un rôle : médias, archive ou données.

Les gestes destructeurs sont gardés : un disque système, monté ou membre d'un LVM, d'un RAID ou d'un volume chiffré est refusé, et formater demande de saisir le numéro de série du disque.

## Serveurs réseau

Une connexion SMB ou NFS (serveur, partage, compte de service) est montée **en lecture seule** sur l'orchestrateur, pour parcourir sans passer par un nœud, et sur les nœuds qui peuvent faire tourner un plugin média. Les montages sont vérifiés et reposés toutes les minutes.

## Accès par dossier

Un accès donne **un dossier** d'une connexion à **un projet**, ou à tous. C'est un geste manuel : sur un serveur tiers, on ne crée rien, on pointe un dossier qui existe.

Un conteneur du projet voit ses dossiers sous `/mnt/ext`, par des montages posés sur le nœud : le cloisonnement ne dépend pas du plugin. Un dossier accordé après le démarrage d'un conteneur y apparaît sans redémarrage.

On ne lit jamais un média sur le réseau : on y navigue, et charger un fichier le copie en local.

## Prérequis

`cifs-utils` et `nfs-common` sur l'orchestrateur et sur les nœuds médias. Le service propose de les installer ; c'est un geste explicite, jamais automatique.

## Licence

GNU GPL v3 ou ultérieure — voir `LICENSE`.
