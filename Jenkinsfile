pipeline {
	agent any

	options {
		disableConcurrentBuilds()
		ansiColor('xterm')
	}
	stages {
		stage('Sync github repo') {
			when { branch 'master' }
			steps {
					ghSync()
			}
		}
	}
}
